"""Unit tests for persistent, ephemeral, and mixed runner cache modes in lodge."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from livery.footman import Failed, Result
from livery.forge.testing import FakeForge
from livery.lodge import _docker as docker_mod
from livery.lodge import _host as host_mod
from livery.lodge import _lifecycle as lifecycle_mod
from livery.lodge import _mount as mount_mod
from livery.lodge import _preview as preview_mod
from livery.lodge import _proc as proc_mod
from livery.lodge import _runners as runners_mod
from livery.lodge._paths import CACHE_MODES, cache_dir, lodge
from livery.lodge._runners import parse_runners


@pytest.fixture
def cache_lodge_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, list[list[str]]]:
    """Isolate lodge data_dir, docker, spawning, and record footman.run argvs."""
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
    alive_pids: set[int] = set()
    next_pid = [60000]
    footman_runs: list[list[str]] = []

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
        return pid

    def _fake_alive(pid: int) -> bool:
        return pid in alive_pids

    def _fake_stop(pid: int, **_kwargs: Any) -> bool:
        alive_pids.discard(pid)
        return True

    def _fake_docker(args: list[str], **_kwargs: Any) -> Result:
        if args and args[0] == "info":
            return Result(code=0, stdout="29.6.2\n", stderr="")
        if "ps" in args:
            return Result(code=0, stdout="running\n", stderr="")
        return Result(code=0, stdout="ok\n", stderr="")

    def _make_run(sink: list[list[str]]) -> Any:
        def _fake_run(argv: list[str], **kwargs: Any) -> Result:
            sink.append(list(argv))
            cwd = kwargs.get("cwd")
            if "generate-access-token" in argv:
                return Result(code=0, stdout="tok-abc\n", stderr="")
            if "register" in argv and isinstance(cwd, Path):
                if "--config" in argv:
                    cfg_path = Path(argv[argv.index("--config") + 1])
                    cfg_path.write_text(
                        'concurrent = 1\n[[runners]]\n  url = "http://localhost/"\n',
                        encoding="utf-8",
                    )
                else:
                    (cwd / ".runner").write_text('{"id": 1}\n', encoding="utf-8")
            return Result(code=0, stdout="ok\n", stderr="")

        return _fake_run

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
    monkeypatch.setattr("livery.lodge._docker.footman.run", _make_run(footman_runs))

    monkeypatch.setattr(host_mod, "SYNC_TOOLS", _fake_sync_tools)
    monkeypatch.setattr(host_mod, "BINARY", _fake_binary)
    monkeypatch.setattr(host_mod, "SPAWN", _fake_spawn)
    monkeypatch.setattr(host_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(host_mod, "STOP", _fake_stop)
    monkeypatch.setattr(host_mod, "HEALTHY", lambda _url: True)
    monkeypatch.setattr(host_mod, "TOKEN_WORKS", lambda _url, tok: bool(tok))
    monkeypatch.setattr(host_mod, "FORGE_FACTORY", lambda _url, _tok: fake_forge)

    monkeypatch.setattr(lifecycle_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(proc_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(preview_mod, "SPAWN", _fake_spawn)
    monkeypatch.setattr(preview_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(preview_mod, "STOP", _fake_stop)
    monkeypatch.setattr(preview_mod, "HEALTHY", lambda _url: True)
    return data_root, footman_runs


def test_parse_runners_cache_qualifiers_and_refusals() -> None:
    assert CACHE_MODES == ("persistent", "ephemeral")

    with pytest.raises(Failed, match="--cache='invalid'"):
        parse_runners("host", default_cache="invalid")
    with pytest.raises(Failed, match="too many ':' qualifiers"):
        parse_runners("host:macos-x64:persistent:extra", native_host="macos-arm64")
    with pytest.raises(Failed, match="unsupported cache qualifier 'sticky'"):
        parse_runners("host:macos-x64:sticky", native_host="macos-arm64")

    default_p = parse_runners("host,container", native_host="macos-arm64")
    assert [(s.raw, s.cache) for s in default_p] == [
        ("host", "persistent"),
        ("container:linux-arm64", "persistent"),
    ]

    default_e = parse_runners(
        "host,host:macos-arm64,host:macos-x64,container,container:linux-x64:persistent*2",
        native_host="macos-arm64",
        default_cache="ephemeral",
    )
    assert [(s.raw, s.cache) for s in default_e] == [
        ("host:ephemeral", "ephemeral"),
        ("host:macos-arm64:ephemeral", "ephemeral"),
        ("host:macos-x64:ephemeral", "ephemeral"),
        ("container:linux-arm64:ephemeral", "ephemeral"),
        ("container:linux-x64:persistent", "persistent"),
        ("container:linux-x64:persistent", "persistent"),
    ]

    mixed = parse_runners("host:persistent,host:ephemeral", native_host="macos-arm64")
    assert [(s.raw, s.cache) for s in mixed] == [
        ("host:persistent", "persistent"),
        ("host:ephemeral", "ephemeral"),
    ]


def test_validate_cache_mode_and_lodge_property(
    cache_lodge_env: tuple[Path, list[list[str]]],
) -> None:
    del cache_lodge_env
    with pytest.raises(Failed, match="--cache='nope'"):
        lifecycle_mod.up("bad-cache", cache="nope", push_config=False)

    target = lodge("cache-prop")
    assert target.cache_mode == "persistent"
    target.write_meta({"name": "cache-prop", "mode": "host", "cache": "bogus"})
    assert target.cache_mode == "persistent"
    target.write_meta({"cache": "ephemeral"})
    assert target.cache_mode == "ephemeral"

    with pytest.raises(Failed, match="already exists with cache ephemeral"):
        lifecycle_mod.up("cache-prop", cache="persistent", push_config=False)


def test_host_gitea_persistent_ephemeral_mixed_and_restart(
    cache_lodge_env: tuple[Path, list[list[str]]],
) -> None:
    del cache_lodge_env
    caches = cache_dir()

    # Pure persistent host lodge: unique slots, capacity 1, persistent cache env.
    pers = lifecycle_mod.up(
        "pers",
        runners="host*2",
        cache="persistent",
        push_config=False,
    )
    assert pers.cache_mode == "persistent"
    cfg1 = (pers.runner_dir(1) / "config.yaml").read_text("utf-8")
    cfg2 = (pers.runner_dir(2) / "config.yaml").read_text("utf-8")
    assert "capacity: 1" in cfg1
    assert f"WORKSHOP_RUNNER_CACHE_DIR: {caches}" in cfg1
    assert "WORKSHOP_RUNNER_SLOT: pers-01" in cfg1
    assert "UV_CACHE_DIR:" in cfg1
    assert "WORKSHOP_RUNNER_SLOT: pers-02" in cfg2

    # Pure ephemeral host lodge: capacity 4, no persistent env vars, actcache kept.
    eph = lifecycle_mod.up(
        "eph",
        runners="host",
        cache="ephemeral",
        push_config=False,
    )
    assert eph.cache_mode == "ephemeral"
    eph_cfg = (eph.runner_dir(1) / "config.yaml").read_text("utf-8")
    assert "capacity: 4" in eph_cfg
    assert "envs:" not in eph_cfg
    assert "WORKSHOP_RUNNER_CACHE_DIR" not in eph_cfg
    assert "WORKSHOP_RUNNER_SLOT" not in eph_cfg
    assert "UV_CACHE_DIR" not in eph_cfg
    assert f"dir: {caches / 'actcache'}" in eph_cfg

    # Mixed host + container and persistent + ephemeral in one lodge.
    mixed = lifecycle_mod.up(
        "mix",
        runners=(
            "host:persistent,host:ephemeral,"
            "container:linux-arm64:persistent,container:linux-arm64:ephemeral"
        ),
        push_config=False,
    )
    mix_r1 = (mixed.runner_dir(1) / "config.yaml").read_text("utf-8")
    mix_r2 = (mixed.runner_dir(2) / "config.yaml").read_text("utf-8")
    assert "WORKSHOP_RUNNER_SLOT: mix-01" in mix_r1
    assert "capacity: 1" in mix_r1
    assert "envs:" not in mix_r2
    assert "capacity: 4" in mix_r2

    compose = (mixed.directory / "compose.yaml").read_text("utf-8")
    r3_block, _, r4_block = compose.partition("  runner-04:")
    assert "WORKSHOP_RUNNER_CACHE_DIR: /cache" in r3_block
    assert "WORKSHOP_RUNNER_SLOT: mix-03" in r3_block
    assert f"{caches}:/cache" in r3_block
    assert "WORKSHOP_RUNNER_CACHE_DIR" not in r4_block
    assert "WORKSHOP_RUNNER_SLOT" not in r4_block
    assert ":/cache\n" not in r4_block
    assert ":/cache/footman\n" not in r4_block
    assert ":/cache/uv\n" not in r4_block
    assert "GITEA_INSTANCE_URL:" in r4_block

    # Restart preserves per-runner cache modes on host runners.
    lifecycle_mod.restart("mix")
    assert "WORKSHOP_RUNNER_SLOT: mix-01" in (
        mixed.runner_dir(1) / "config.yaml"
    ).read_text("utf-8")
    assert "envs:" not in (mixed.runner_dir(2) / "config.yaml").read_text("utf-8")


def test_gitlab_compose_and_host_runner_cache_modes(
    cache_lodge_env: tuple[Path, list[list[str]]],
) -> None:
    _data_root, footman_runs = cache_lodge_env
    target = lodge("gl-cache")
    pers_spec = parse_runners(
        "container:linux-arm64:persistent", native_host="macos-arm64"
    )[0]
    eph_spec = parse_runners(
        "container:linux-arm64:ephemeral", native_host="macos-arm64"
    )[0]

    pers_yaml = docker_mod.render_compose_yaml(
        target,
        forge_kind="gitlab",
        include_forge=True,
        port=8929,
        public_host="localhost",
        container_runners=[(1, pers_spec, "gl-cache-linux-arm64-01")],
    )
    _, _, pers_runner = pers_yaml.partition("  runner-01:")
    assert "    environment:\n" in pers_runner
    assert "WORKSHOP_RUNNER_CACHE_DIR: /cache" in pers_runner
    assert "WORKSHOP_RUNNER_SLOT: gl-cache-01" in pers_runner

    eph_yaml = docker_mod.render_compose_yaml(
        target,
        forge_kind="gitlab",
        include_forge=True,
        port=8929,
        public_host="localhost",
        container_runners=[(1, eph_spec, "gl-cache-linux-arm64-01")],
    )
    _, _, eph_runner = eph_yaml.partition("  runner-01:")
    assert "    environment:\n" not in eph_runner
    assert "WORKSHOP_RUNNER_CACHE_DIR" not in eph_runner
    assert ":/cache/uv" not in eph_runner

    # Host gitlab-runner registration includes/omits cache --env flags per spec.
    fake_exe = target.directory / "gitlab-runner"
    host_pers = parse_runners("host:persistent", native_host="macos-arm64")[0]
    host_eph = parse_runners("host:ephemeral", native_host="macos-arm64")[0]
    docker_mod._start_host_gitlab_runner(
        target, fake_exe, 1, "http://localhost:8929", "tok", host_pers
    )
    docker_mod._start_host_gitlab_runner(
        target, fake_exe, 2, "http://localhost:8929", "tok", host_eph
    )
    reg_pers = " ".join(footman_runs[0])
    reg_eph = " ".join(footman_runs[1])
    assert "WORKSHOP_RUNNER_CACHE_DIR=" in reg_pers
    assert "WORKSHOP_RUNNER_SLOT=gl-cache-01" in reg_pers
    assert "UV_CACHE_DIR=" in reg_pers
    assert "WORKSHOP_RUNNER_CACHE_DIR=" not in reg_eph
    assert "WORKSHOP_RUNNER_SLOT=" not in reg_eph
    assert "UV_CACHE_DIR=" not in reg_eph


def test_mount_and_create_forward_cache_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def _fake_up(**kwargs: Any) -> Any:
        seen.append(("up", kwargs))
        return lodge("x")

    def _fake_create(source: str, **kwargs: Any) -> Path:
        seen.append(("create", {"source": source, **kwargs}))
        return Path(".")

    monkeypatch.setattr(lifecycle_mod, "up", _fake_up)
    monkeypatch.setattr(lifecycle_mod, "create", _fake_create)

    mount_mod.lodge_up(name="m-up", cache="ephemeral")
    mount_mod.lodge_create("repo", name="m-cr", cache="ephemeral")

    assert seen[0][0] == "up" and seen[0][1]["cache"] == "ephemeral"
    assert seen[1][0] == "create" and seen[1][1]["cache"] == "ephemeral"
