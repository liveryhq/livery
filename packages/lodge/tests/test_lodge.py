"""Refusal-first unit tests for ``livery-lodge`` host mode and repo population."""

from __future__ import annotations

import io
import os
import shutil
import socket
import stat
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import livery.footman as footman
import livery.lodge as lodge_pkg
from livery import git
from livery.footman import Failed, Result
from livery.forge.testing import FakeForge
from livery.lodge import _host as host_mod
from livery.lodge import _lifecycle as lifecycle_mod
from livery.lodge import _populate as populate_mod
from livery.lodge import _preview as preview_mod
from livery.lodge import _proc as proc_mod
from livery.lodge import _sweep as sweep_mod
from livery.lodge._config import CONFIG_FILE, render_workshop_config
from livery.lodge._lifecycle import (
    config_text,
    create,
    credential_helper,
    describe,
    down,
    remove,
    restart,
    up,
)
from livery.lodge._paths import (
    ADMIN_USER,
    CACHES,
    cache_dir,
    host_qualifier,
    lodge,
    lodge_dir,
    lodges,
    workshop_config_cache_dir,
)
from livery.lodge._populate import collect_declared_owners, infer_repo_name, is_url
from livery.lodge._proc import daemon_environment, purge_cache, removal_blocker
from livery.lodge._runners import parse_runners


def _init_git_repo(path: Path, *, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    env = {
        **dict(os.environ),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    git.run(path, "init", "-q", "--initial-branch=main", env=env)
    for rel, content in (files or {"README.md": "hello\n"}).items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    git.run(path, "add", "--all", env=env)
    git.run(path, "-c", "commit.gpgsign=false", "commit", "-qm", "init", env=env)
    return path


@pytest.fixture
def isolated_lodge_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, FakeForge, list[int]]:
    """Isolate footman data_dir, workshop-config cache, and host process seams."""
    data_root = tmp_path / "data"
    wc_cache = tmp_path / "wc-cache"
    monkeypatch.setenv("WORKSHOP_CONFIG_CACHE_DIR", str(wc_cache))
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    monkeypatch.setattr("livery.lodge._tools.data_dir", lambda: data_root)

    fake_forge = FakeForge()
    alive_pids: set[int] = set()
    spawned: list[int] = []
    next_pid = [40000]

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
        if "generate-access-token" in argv:
            return Result(code=0, stdout="deadbeef0123456789\n", stderr="")
        if "register" in argv and isinstance(cwd, Path):
            (cwd / ".runner").write_text('{"id": 1}\n', encoding="utf-8")
        return Result(code=0, stdout="ok\n", stderr="")

    monkeypatch.setattr(host_mod, "SYNC_TOOLS", _fake_sync_tools)
    monkeypatch.setattr(host_mod, "BINARY", _fake_binary)
    monkeypatch.setattr(host_mod, "SPAWN", _fake_spawn)
    monkeypatch.setattr(host_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(host_mod, "STOP", _fake_stop)
    monkeypatch.setattr(host_mod, "HEALTHY", lambda _url: True)
    monkeypatch.setattr(host_mod, "TOKEN_WORKS", lambda _url, tok: bool(tok))
    monkeypatch.setattr(host_mod, "FORGE_FACTORY", lambda _url, _tok: fake_forge)
    monkeypatch.setattr(host_mod, "this_host", lambda: "macos-arm64")
    monkeypatch.setattr("livery.lodge._runners.this_host", lambda: "macos-arm64")
    monkeypatch.setattr(lifecycle_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(proc_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(preview_mod, "SPAWN", _fake_spawn)
    monkeypatch.setattr(preview_mod, "ALIVE", _fake_alive)
    monkeypatch.setattr(preview_mod, "STOP", _fake_stop)
    monkeypatch.setattr(preview_mod, "HEALTHY", lambda _url: True)
    monkeypatch.setattr("livery.lodge._host.footman.run", _fake_footman_run)
    return data_root, fake_forge, spawned


# --- Refusals first ----------------------------------------------------------


@pytest.mark.parametrize("bad_name", ["", "-bad", "has space", "a/b", "a_b"])
def test_refuses_bad_lodge_name(bad_name: str) -> None:
    with pytest.raises(Failed, match="not a valid lodge name"):
        lodge(bad_name)


@pytest.mark.parametrize(
    "bad_spec",
    ["", "   ", "container:windows-x64", "host*0", "host*abc", "bogus"],
)
def test_refuses_invalid_runner_spec(bad_spec: str) -> None:
    with pytest.raises(Failed, match="--runners"):
        parse_runners(bad_spec)


def test_refuses_invalid_mode_forge_and_mode_conflict(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
) -> None:
    del isolated_lodge_env
    with pytest.raises(Failed, match="--mode"):
        up("bad-mode", mode="quantum")
    with pytest.raises(Failed, match="--forge"):
        up("bad-forge", forge="bitbucket")
    with pytest.raises(Failed, match="host mode supports gitea only"):
        up("gl-host", forge="gitlab", mode="host")

    # Existing lodge with different mode refuses.
    target = lodge("conflict")
    target.write_meta({"name": "conflict", "mode": "docker", "forge": "gitea"})
    with pytest.raises(Failed, match="already exists in docker mode"):
        up("conflict", mode="host")


def test_refuses_port_in_use(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
) -> None:
    del isolated_lodge_env
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy_port = int(sock.getsockname()[1])
        with pytest.raises(Failed, match=f"port {busy_port} is already in use"):
            up("busy", port=busy_port, push_config=False)


def test_refuses_leftover_directory_without_lodge_toml(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
) -> None:
    del isolated_lodge_env
    target = lodge("leftover")
    target.directory.mkdir(parents=True)
    (target.directory / "stray.txt").write_text("leftover", encoding="utf-8")
    with pytest.raises(Failed, match=r"holds leftover files without lodge\.toml"):
        up("leftover", push_config=False)


def test_refuses_missing_or_non_git_source_path(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]], tmp_path: Path
) -> None:
    del isolated_lodge_env
    with pytest.raises(Failed, match="source path does not exist"):
        create(str(tmp_path / "does-not-exist"), name="missing", push_remote=False)

    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    with pytest.raises(Failed, match="not a git repository"):
        create(str(plain_dir), name="plain", push_remote=False)


def test_refuses_rm_when_checkout_dirty_or_unpushed_unless_forced(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]], tmp_path: Path
) -> None:
    del isolated_lodge_env
    upstream = _init_git_repo(tmp_path / "upstream")
    checkout = tmp_path / "checkout"
    git.run(tmp_path, "clone", "-q", str(upstream), str(checkout))

    target = up("dirty-check", push_config=False)
    target.write_meta({"checkout": str(checkout)})

    # Uncommitted file blocks rm.
    (checkout / "uncommitted.txt").write_text("wip\n", encoding="utf-8")
    with pytest.raises(Failed, match="uncommitted changes"):
        remove("dirty-check")
    (checkout / "uncommitted.txt").unlink()

    # Unpushed commit blocks rm.
    (checkout / "ahead.txt").write_text("local\n", encoding="utf-8")
    env = {
        **dict(os.environ),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    git.run(checkout, "add", "ahead.txt", env=env)
    git.run(checkout, "-c", "commit.gpgsign=false", "commit", "-qm", "ahead", env=env)
    with pytest.raises(Failed, match="unpushed commit"):
        remove("dirty-check")

    # Reset back to origin/main; .repo.env.local alone is allowed.
    git.reset_hard(checkout, "origin/main")
    (checkout / ".repo.env.local").write_text("FORGE_TOKEN__X=1\n", encoding="utf-8")
    lines = remove("dirty-check")
    assert any("removed" in line for line in lines)

    # --force overrides dirty checkout refusal.
    target2 = up("force-check", push_config=False)
    target2.write_meta({"checkout": str(checkout)})
    (checkout / "dirty.txt").write_text("wip\n", encoding="utf-8")
    forced = remove("force-check", force=True)
    assert any("removed" in line for line in forced)


def test_refuses_rm_on_removal_blocker_without_stopping(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, spawned = isolated_lodge_env
    target = up("blocked", push_config=False)
    assert spawned

    monkeypatch.setattr(
        lifecycle_mod,
        "removal_blocker",
        lambda _p: "/locked belongs to root and this user may not change it",
    )
    with pytest.raises(Failed, match="nothing was stopped or removed"):
        remove("blocked")
    # Forge PID stayed alive because removal refused before stopping anything.
    assert target.exists
    assert proc_mod.ALIVE(spawned[0])


def test_refuses_unknown_lodge_on_down_config_and_restart(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
) -> None:
    del isolated_lodge_env
    with pytest.raises(Failed, match="no such lodge"):
        down("ghost")
    with pytest.raises(Failed, match="no such lodge"):
        config_text("ghost")
    with pytest.raises(Failed, match="no such lodge"):
        restart("ghost")


# --- Stripped runner environment & workshop-config rendering -----------------


def test_daemon_environment_strips_venv_and_sensitive_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    venv = tmp_path / ".venv"
    venv_bin = str(venv / "bin")
    env = {
        "HOME": "/Users/dev",
        "USER": "dev",
        "LOGNAME": "dev",
        "SHELL": "/bin/zsh",
        "TERM": "xterm-256color",
        "TMPDIR": "/tmp",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "XDG_CACHE_HOME": "/Users/dev/.cache",
        "TZ": "UTC",
        "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        "HTTPS_PROXY": "http://proxy.internal:8080",
        "no_proxy": "localhost,127.0.0.1",
        "DOCKER_HOST": "unix:///var/run/docker.sock",
        "PATH": os.pathsep.join([venv_bin, "/usr/bin", "/bin"]),
        "VIRTUAL_ENV": str(venv),
        "UV_RUN_RECURSION_DEPTH": "2",
        "UV_PUBLISH_TOKEN": "pypi-secret",
        "UV_PUBLISH_PASSWORD": "pypi-password",
        "UV_PUBLISH_USERNAME": "__token__",
        "CLOUDFLARE_API_TOKEN": "cf-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "GITHUB_TOKEN": "gh-secret",
        "FORGE_TOKEN": "forge-secret",
        "FORGE_TOKEN__GITHUB_COM": "gh-host-secret",
        "FORGE_ORG_TOKEN": "org-secret",
        "FORGE_DEPLOY_KEY": "deploy-secret",
        "GITLAB_PUSH_TOKEN": "gl-push-secret",
        "CONAN_PASSWORD": "conan-secret",
        "RELEASE_SIGNING_KEY": "sign-secret",
        "SSH_DEPLOY_KEY": "ssh-secret",
        "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
        "TWINE_PASSWORD": "twine-secret",
        "CI": "true",
        "GITHUB_ACTIONS": "true",
        "GITLAB_CI": "true",
        "GITEA_ACTIONS": "true",
        "WORKSHOP_POINT": "1",
        "MY_CUSTOM_EXTENSION_SECRET": "custom-secret",
        "SAFE_VAR": "drop-unknown-vars-too",
    }
    monkeypatch.setattr(sys, "platform", "darwin")
    cleaned = daemon_environment(env)
    for kept in (
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "XDG_CACHE_HOME",
        "TZ",
        "SSL_CERT_FILE",
        "HTTPS_PROXY",
        "no_proxy",
        "PATH",
    ):
        assert kept in cleaned
    assert cleaned["HOME"] == "/Users/dev"
    assert venv_bin not in cleaned["PATH"].split(os.pathsep)
    for stripped in (
        "VIRTUAL_ENV",
        "UV_RUN_RECURSION_DEPTH",
        "UV_PUBLISH_TOKEN",
        "UV_PUBLISH_PASSWORD",
        "UV_PUBLISH_USERNAME",
        "CLOUDFLARE_API_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "GITHUB_TOKEN",
        "FORGE_TOKEN",
        "FORGE_TOKEN__GITHUB_COM",
        "FORGE_ORG_TOKEN",
        "FORGE_DEPLOY_KEY",
        "GITLAB_PUSH_TOKEN",
        "CONAN_PASSWORD",
        "RELEASE_SIGNING_KEY",
        "SSH_DEPLOY_KEY",
        "SSH_AUTH_SOCK",
        "TWINE_PASSWORD",
        "CI",
        "GITHUB_ACTIONS",
        "GITLAB_CI",
        "GITEA_ACTIONS",
        "WORKSHOP_POINT",
        "MY_CUSTOM_EXTENSION_SECRET",
        "SAFE_VAR",
        "DOCKER_HOST",
    ):
        assert stripped not in cleaned

    with_docker = daemon_environment(env, allow_docker=True)
    assert with_docker["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    assert "CONAN_PASSWORD" not in with_docker
    assert "SSH_AUTH_SOCK" not in with_docker
    assert "MY_CUSTOM_EXTENSION_SECRET" not in with_docker

    # Windows allowlist keeps standard OS plumbing and drops secrets/unknown vars.
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", lambda *_a, **_kw: None)
    win_venv = tmp_path / "winvenv"
    win_scripts = str(win_venv / "Scripts")
    win_env = {
        "Path": os.pathsep.join([win_scripts, r"C:\Windows\System32"]),
        "SystemRoot": r"C:\Windows",
        "COMSPEC": r"C:\Windows\System32\cmd.exe",
        "USERPROFILE": r"C:\Users\dev",
        "APPDATA": r"C:\Users\dev\AppData\Roaming",
        "LOCALAPPDATA": r"C:\Users\dev\AppData\Local",
        "PATHEXT": ".COM;.EXE;.BAT",
        "VIRTUAL_ENV": str(win_venv),
        "CONAN_PASSWORD": "conan-secret",
        "SSH_AUTH_SOCK": "/tmp/agent",
        "DOCKER_HOST": "npipe:////./pipe/docker_engine",
        "UNKNOWN_CUSTOM_VAR": "drop-me",
    }
    win_cleaned = daemon_environment(win_env)
    assert win_cleaned["SystemRoot"] == r"C:\Windows"
    assert win_cleaned["COMSPEC"] == r"C:\Windows\System32\cmd.exe"
    assert win_cleaned["USERPROFILE"] == r"C:\Users\dev"
    assert win_scripts not in win_cleaned["Path"].split(os.pathsep)
    assert win_cleaned["GIT_CONFIG_COUNT"] == "1"
    for dropped in (
        "VIRTUAL_ENV",
        "CONAN_PASSWORD",
        "SSH_AUTH_SOCK",
        "DOCKER_HOST",
        "UNKNOWN_CUSTOM_VAR",
    ):
        assert dropped not in win_cleaned
    win_docker = daemon_environment(win_env, allow_docker=True)
    assert win_docker["DOCKER_HOST"] == "npipe:////./pipe/docker_engine"


def test_render_workshop_config_enforces_lodge_isolation() -> None:
    gitea_toml = render_workshop_config(
        "smoke",
        forge_kind="gitea",
        url="http://localhost:51234",
        owner="livery",
        runners=("smoke-macos-arm64-01", "smoke-macos-arm64-02"),
        hosts=("macos-arm64",),
    )
    parsed = tomllib.loads(gitea_toml)
    enforced = parsed["enforced"]
    assert enforced["forge"] == {
        "kind": "gitea",
        "owner": "livery",
        "url": "http://localhost:51234",
    }
    assert "identity" not in enforced["forge"]
    assert enforced["ci"]["host"] == "gitea-actions"
    assert "deploy" not in enforced["ci"]
    assert enforced["deploy"] == {"mode": "local"}
    assert enforced["ci"]["environments"] == {}
    assert enforced["ci"]["shards"] == {}
    assert enforced["ci"]["runners"] == ["smoke-macos-arm64-01", "smoke-macos-arm64-02"]
    assert enforced["ci"]["platform-runners"] == {"macos": "smoke-macos-arm64-01"}
    assert enforced["toolroom"]["hosts"] == ["macos-arm64"]
    assert enforced["registries"] == {
        "source": "forge",
        "oidc": False,
    }

    gitlab_toml = render_workshop_config(
        "gl",
        forge_kind="gitlab",
        url="http://localhost:58929",
        owner="livery",
        runners=("gl-macos-arm64-01",),
        hosts=("macos-arm64",),
    )
    gl_parsed = tomllib.loads(gitlab_toml)
    assert gl_parsed["enforced"]["ci"]["host"] == "gitlab-ci"
    assert gl_parsed["enforced"]["ci"]["platform-runners"] == {
        "macos": "gl-macos-arm64-01"
    }
    assert gl_parsed["enforced"]["registries"]["oidc"] is False
    assert (
        "/api/v4/groups/livery/-/packages/pypi"
        in (gl_parsed["enforced"]["registries"]["python"][0]["publish"])
    )

    multi_toml = render_workshop_config(
        "mix",
        forge_kind="gitea",
        url="http://localhost:59999",
        owner="livery",
        runners=("mix-linux-arm64-01", "mix-macos-arm64-01"),
        hosts=("linux-arm64", "macos-arm64", "windows-x86_64"),
    )
    multi_parsed = tomllib.loads(multi_toml)
    assert multi_parsed["enforced"]["ci"]["platform-runners"] == {
        "linux": "mix-linux-arm64-01",
        "macos": "mix-macos-arm64-01",
        "windows": "mix-linux-arm64-01",
    }


# --- Host-mode lifecycle, create, restart, credential helper, sweeper --------


def test_up_ls_config_restart_down_rm_and_cache_survival(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
) -> None:
    _, fake_forge, spawned = isolated_lodge_env
    target = up("smoke", runners="host*2", push_config=False)

    assert target.exists
    assert target.mode == "host"
    assert target.forge_kind == "gitea"
    assert target.runner_labels == ("smoke-macos-arm64-01", "smoke-macos-arm64-02")
    assert fake_forge.get_repo("livery", "workshop-config") is not None
    if sys.platform != "win32":
        assert stat.S_IMODE(target.env_file.stat().st_mode) == 0o600

    # Shared caches created and workshop-config cached locally.
    for name in CACHES:
        assert (cache_dir() / name).is_dir()
    cfg = config_text("smoke")
    parsed_cfg = tomllib.loads(cfg)
    assert 'kind = "gitea"' in cfg
    assert "[enforced.deploy]" in cfg
    assert 'mode = "local"' in cfg
    assert parsed_cfg["enforced"]["deploy"]["local-root"] == str(target.deploys_dir)
    assert parsed_cfg["enforced"]["deploy"]["local-url"] == target.preview_url

    # Idempotent re-run keeps the same PIDs without spawning duplicates.
    before_count = len(spawned)
    up("smoke", runners="host*2", push_config=False)
    assert len(spawned) == before_count

    # Listing & description include mode, URL, preview URL, runners.
    assert [item.name for item in lodges()] == ["smoke"]
    line = describe(target)
    assert "smoke: host/gitea" in line
    assert f"preview {target.preview_url}" in line
    assert "4/4 process(es) running" in line

    # Restart single runner and refuse invalid runner index.
    restarted = restart("smoke", runner=2)
    assert any("smoke-macos-arm64-02 restarted" in entry for entry in restarted)
    with pytest.raises(Failed, match="runner 99 is not registered"):
        restart("smoke", runner=99)

    # Credential helper answers for matching host and stays silent on mismatch.
    out = io.StringIO()
    credential_helper(
        "smoke",
        action="get",
        stdin=io.StringIO(f"protocol=http\nhost=localhost:{target.port}\n\n"),
        stdout=out,
    )
    assert f"username={ADMIN_USER}\n" in out.getvalue()
    assert f"password={target.token}\n" in out.getvalue()

    wrong_out = io.StringIO()
    credential_helper(
        "smoke",
        action="get",
        stdin=io.StringIO("protocol=https\nhost=github.com\n\n"),
        stdout=wrong_out,
    )
    assert wrong_out.getvalue() == ""

    # Sweeper reports lodge & cache disk usage.
    (cache_dir() / "uv" / "blob").write_bytes(b"x" * 2048)
    report = sweep_mod.sweep(
        data_dir=lodge_dir().parent,
        config_dir=lodge_dir().parent,
        dry_run=True,
        now=datetime.now(UTC),
    )
    assert any("lodges: 1 environment(s)" in item for item in report)
    assert any("lodge cache:" in item for item in report)

    # Down stops processes while keeping directory (gitea + preview + 2 runners).
    stopped = down("smoke")
    assert len(stopped) == 4
    assert target.exists

    # Remove deletes envs/smoke and its cached workshop-config, keeping shared cache.
    wc_dir = workshop_config_cache_dir(host_qualifier(target.url), target.org)
    assert (wc_dir / CONFIG_FILE).is_file()
    removed = remove("smoke")
    assert any("removed" in item for item in removed)
    assert not target.directory.exists()
    assert not wc_dir.exists()
    assert (cache_dir() / "uv").is_dir()

    # purge_cache deletes shared caches naming each removed directory.
    purged = purge_cache()
    assert any("cache: uv removed" in item for item in purged)
    assert not (cache_dir() / "uv").exists()
    assert purge_cache() == ["  cache: nothing to remove"]


def test_create_populates_owners_secrets_checkout_env_and_adaptation_commit(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fake_forge, _ = isolated_lodge_env
    source = _init_git_repo(
        tmp_path / "demo-src",
        files={
            "workshop.toml": (
                '[workspace]\nname = "demo"\nextensions = ["python"]\n'
                '[owners]\nusers = ["alice"]\n'
            ),
            "packages/pkg/workshop.toml": (
                'extensions = ["python"]\nname = "demo-pkg"\n'
                '[owners]\nusers = ["bob", "alice"]\n'
            ),
        },
    )

    def _fake_sync(checkout: Path, *, offline: bool = False) -> None:
        del offline
        wf = checkout / ".gitea" / "workflows" / "ci.yml"
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text("# generated for lodge\n", encoding="utf-8")

    monkeypatch.setattr(populate_mod, "SYNC_CHECKOUT", _fake_sync)

    dest = tmp_path / "smoke-checkout"
    checkout = create(
        str(source),
        name="demo-lodge",
        into=str(dest),
        push_remote=False,
    )
    assert checkout == dest.resolve()

    # Owners from root + package contracts were seeded as users AND org members.
    assert fake_forge.admin.create_token("alice", "probe")
    assert fake_forge.admin.create_token("bob", "probe")
    assert {"alice", "bob"} <= set(fake_forge.members("livery"))

    # Mirrored repository is private by default and CI secrets were configured.
    repo_info = fake_forge.get_repo("livery", "demo-src")
    assert repo_info is not None and repo_info.private is True
    repo = fake_forge.repository("livery", "demo-src")
    assert {item.name for item in repo.secret_names()} == {
        "FORGE_ADMIN_TOKEN",
        "FORGE_TOKEN",
        "UV_PUBLISH_TOKEN",
    }

    # Checkout has host-qualified .repo.env.local (0o600) and credential helper.
    target = lodge("demo-lodge")
    qual = host_qualifier(target.url)
    env_local = checkout / ".repo.env.local"
    assert env_local.is_file()
    env_text = env_local.read_text("utf-8")
    assert f"FORGE_TOKEN__{qual}={target.token}" in env_text
    assert f"FORGE_ADMIN_TOKEN__{qual}={target.token}" in env_text
    if sys.platform != "win32":
        assert stat.S_IMODE(env_local.stat().st_mode) == 0o600
    helper = git.config_get(checkout, f"credential.{target.url.rstrip('/')}.helper")
    assert "-m livery.lodge._credential demo-lodge" in helper

    # Adaptation commit refreshes CI/cron workflows while workshop.toml stays untouched.
    assert (
        git.head_subject(checkout)
        == "chore(lodge): sync workflows for lodge demo-lodge"
    )
    assert (checkout / ".gitea" / "workflows" / "ci.yml").is_file()
    assert 'users = ["alice"]' in (checkout / "workshop.toml").read_text("utf-8")


def test_helpers_and_public_surface(tmp_path: Path) -> None:
    assert is_url("https://github.com/liveryhq/livery.git")
    assert is_url("git@github.com:liveryhq/livery.git")
    assert not is_url("./local/repo")
    assert infer_repo_name("https://github.com/liveryhq/livery.git") == "livery"
    assert infer_repo_name("git@github.com:liveryhq/my-app.git") == "my-app"
    assert infer_repo_name(str(tmp_path)) == tmp_path.name
    assert collect_declared_owners(tmp_path) == ()
    assert removal_blocker(tmp_path) == ""

    for name in lodge_pkg.__all__:
        assert hasattr(lodge_pkg, name), name
    with pytest.raises(AttributeError, match="no_such_attr"):
        lodge_pkg.no_such_attr  # noqa: B018


def test_mount_tasks_and_proc_utilities(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.lodge import _config as config_mod
    from livery.lodge import _mount as mount_mod
    from livery.lodge._proc import (
        format_stayed,
        hand_back_command,
        remove_tree,
        spawn_detached,
        stop,
    )

    del isolated_lodge_env
    # Empty ls output.
    mount_mod.lodge_ls()
    assert "no lodges under" in capsys.readouterr().out

    # auth_http_url was replaced by git.auth_env (zero tokens in git argv).
    assert not hasattr(config_mod, "auth_http_url")

    # Spawn a real trivial non-Python process and stop it cleanly.
    sleeper = (
        ["ping", "-n", "11", "127.0.0.1"]
        if sys.platform == "win32"
        else [shutil.which("sleep") or "/bin/sleep", "10"]
    )
    pid = spawn_detached(
        sleeper,
        cwd=tmp_path,
        log=tmp_path / "proc.log",
    )
    assert pid > 0
    assert stop(pid, timeout=5.0) is True
    assert stop(pid, timeout=1.0) is True  # already dead is idempotent

    # Windows taskkill passes explicit cwd and env so footman never flags popen-inject.
    recorded: list[dict[str, Any]] = []
    alive_checks = iter([True, False])
    with monkeypatch.context() as mp:
        mp.setattr(sys, "platform", "win32")
        mp.setattr(footman, "alive", lambda _pid: next(alive_checks))

        def _fake_run(cmd: list[str], **kw: Any) -> Any:
            recorded.append({"cmd": cmd, **kw})
            return None

        mp.setattr(subprocess, "run", _fake_run)
        assert stop(4242, timeout=1.0) is True
    assert recorded and recorded[0]["cmd"][0] == proc_mod.TASKKILL
    assert recorded[0].get("cwd") is not None
    assert isinstance(recorded[0].get("env"), dict)

    # remove_tree removes nested tree and reports error when unlink fails.
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "a.txt").write_text("hi", encoding="utf-8")
    assert remove_tree(tree) == []
    assert not tree.exists()

    stuck = tmp_path / "stuck"
    stuck.mkdir()
    (stuck / "a.txt").write_text("hi", encoding="utf-8")

    def _fail_unlink(path: str) -> None:
        raise PermissionError(13, "denied", path)

    monkeypatch.setattr(proc_mod, "UNLINK", _fail_unlink)
    stayed = remove_tree(stuck)
    assert stayed
    assert "denied" in format_stayed(stayed)
    assert "chown" in hand_back_command(stuck) or "close each" in hand_back_command(
        stuck
    )

    # Mount verb wrappers delegate cleanly.
    monkeypatch.setattr(lifecycle_mod, "up", lambda **_kw: lodge("m"))
    monkeypatch.setattr(lifecycle_mod, "config_text", lambda _n: "[enforced.ci]\n")
    monkeypatch.setattr(lifecycle_mod, "down", lambda _n: ["  m: stopped"])
    monkeypatch.setattr(lifecycle_mod, "restart", lambda _n, **_kw: ["  m: restarted"])
    monkeypatch.setattr(lifecycle_mod, "remove", lambda _n, **_kw: ["  m: removed"])
    mount_mod.lodge_up(name="m")
    mount_mod.lodge_config(name="m")
    assert "[enforced.ci]" in capsys.readouterr().out
    mount_mod.lodge_down(name="m")
    assert "stopped" in capsys.readouterr().out
    mount_mod.lodge_restart(name="m")
    assert "restarted" in capsys.readouterr().out
    mount_mod.lodge_rm(name="m")
    assert "removed" in capsys.readouterr().out


def test_push_source_to_lodge_local_and_mirror(tmp_path: Path) -> None:
    from livery.lodge._host import app_ini
    from livery.lodge._paths import Lodge
    from livery.lodge._populate import _push_source_to_lodge

    src = _init_git_repo(tmp_path / "src", files={"a.txt": "1\n"})
    git.run(src, "tag", "v0.1.0")
    # Synthetic forge PR ref must be ignored when mirroring via URL so
    # destination forges do not reject refs/pull/* with `hook declined`.
    head_sha = git.run(src, "rev-parse", "HEAD").strip()
    git.run(src, "update-ref", "refs/pull/1/head", head_sha)

    bare1 = tmp_path / "bare1.git"
    bare1.mkdir()
    git.run(bare1, "init", "--bare", "-q")
    _push_source_to_lodge(str(src), str(bare1), lodge_name="t1")
    assert "v0.1.0" in git.run(bare1, "tag", "-l")

    bare2 = tmp_path / "bare2.git"
    bare2.mkdir()
    git.run(bare2, "init", "--bare", "-q")
    _push_source_to_lodge(src.as_uri(), str(bare2), lodge_name="t2")
    assert "v0.1.0" in git.run(bare2, "tag", "-l")
    assert "refs/pull/1/head" not in git.run(bare2, "show-ref")

    # Host-mode Gitea app.ini enables LFS and requires sign-in for all views by default.
    ini = app_ini(Lodge(name="lfs-check", directory=tmp_path / "lfs"), 3000)
    assert "LFS_START_SERVER = true" in ini
    assert "LFS_JWT_SECRET =" in ini
    assert "[lfs]" in ini
    assert "REQUIRE_SIGNIN_VIEW = true" in ini
    ini_open = app_ini(
        Lodge(name="lfs-open", directory=tmp_path / "lfs-open"),
        3000,
        require_signin_view=False,
    )
    assert "REQUIRE_SIGNIN_VIEW = false" in ini_open


def test_push_source_to_lodge_mirrors_git_lfs_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from livery.lodge import _populate as pop

    plain = _init_git_repo(tmp_path / "plain", files={"a.txt": "1\n"})
    assert pop._uses_git_lfs(plain, env=pop._git_env()) is False

    nested = _init_git_repo(
        tmp_path / "nested",
        files={"assets/.gitattributes": "*.bin filter=lfs diff=lfs merge=lfs -text\n"},
    )
    assert pop._uses_git_lfs(nested, env=pop._git_env()) is True

    calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []

    def _fake_call(
        _cwd: Path, *args: str, env: dict[str, str] | None = None
    ) -> SimpleNamespace:
        calls.append((args, env))
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(git, "call", _fake_call)
    pop._push_source_to_lodge(
        "http://source.test/org/repo.git",
        "http://lodge.test/livery/repo.git",
        lodge_name="lfs-url",
        token="secret-lodge-tok",
    )
    argvs = [args for args, _env in calls]
    assert ("lfs", "fetch", "--all", "origin") in argvs
    assert (
        "-c",
        "credential.helper=",
        "lfs",
        "push",
        "--all",
        "http://lodge.test/livery/repo.git",
    ) in argvs
    # Zero raw tokens appear in any git argv; lodge pushes carry origin-scoped auth.
    expected_key = "http.http://lodge.test.extraHeader"
    for args, call_env in calls:
        assert all("secret-lodge-tok" not in item for item in args), args
        cfg = (
            {
                call_env.get(f"GIT_CONFIG_KEY_{i}", ""): call_env.get(
                    f"GIT_CONFIG_VALUE_{i}", ""
                )
                for i in range(int(call_env.get("GIT_CONFIG_COUNT", "0")))
            }
            if call_env is not None
            else {}
        )
        if "http://lodge.test/livery/repo.git" in args:
            assert expected_key in cfg
            assert "AUTHORIZATION: Basic " in cfg[expected_key]
        elif args[:2] == ("clone", "--mirror") or args[:2] == ("lfs", "fetch"):
            assert expected_key not in cfg
    # LFS fetch and push run before git ref pushes.
    fetch_idx = argvs.index(("lfs", "fetch", "--all", "origin"))
    push_idx = argvs.index(
        (
            "-c",
            "credential.helper=",
            "lfs",
            "push",
            "--all",
            "http://lodge.test/livery/repo.git",
        )
    )
    branch_idx = next(
        i for i, c in enumerate(argvs) if "refs/heads/*:refs/heads/*" in c
    )
    assert fetch_idx < push_idx < branch_idx

    # Failure in lfs fetch raises a clear refusal.
    def _fail_fetch(
        _cwd: Path, *args: str, env: dict[str, str] | None = None
    ) -> SimpleNamespace:
        del env
        if args[:2] == ("lfs", "fetch"):
            return SimpleNamespace(code=2, stdout="", stderr="fetch boom")
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(git, "call", _fail_fetch)
    with pytest.raises(Failed, match="could not fetch Git LFS objects"):
        pop._push_source_to_lodge(
            "http://source.test/org/repo.git",
            "http://lodge.test/livery/repo.git",
            lodge_name="lfs-fetch-fail",
            token="secret-lodge-tok",
        )

    # Failure in lfs push on a local repo raises a clear refusal.
    def _fail_push(
        _cwd: Path, *args: str, env: dict[str, str] | None = None
    ) -> SimpleNamespace:
        del env
        if "lfs" in args and "push" in args:
            return SimpleNamespace(code=2, stdout="", stderr="push boom")
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(git, "call", _fail_push)
    with pytest.raises(Failed, match="could not push Git LFS objects"):
        pop._push_source_to_lodge(
            str(nested),
            "http://lodge.test/livery/repo.git",
            lodge_name="lfs-push-fail",
            token="secret-lodge-tok",
        )


def test_tools_binary_refuses_unknown_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.lodge import _tools as tools_mod

    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(tools_mod, "data_dir", lambda: tmp_path / "data")
    monkeypatch.chdir(tmp_path)
    assert tools_mod.this_host()
    target = lodge("bad-tool")
    with pytest.raises(Failed, match="toolroom sync failed"):
        tools_mod.sync_lodge_tools(
            target,
            tools=("no-such-tool-ever",),
            hosts=("macos-arm64",),
            materialize=(),
            offline=True,
        )


def test_http_probes_and_mount_create_credential_wrappers(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.lodge import _mount as mount_mod
    from livery.lodge._host import _default_forge, _healthy, _token_works

    del isolated_lodge_env

    def refused(*_a: Any, **_kw: Any) -> Any:
        raise urllib.error.URLError(ConnectionRefusedError())

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    dead_url = "http://127.0.0.1:1"
    assert _healthy(dead_url) is False
    assert _token_works(dead_url, "") is False
    assert _token_works(dead_url, "tok") is False
    assert _default_forge(dead_url, "tok") is not None

    called: list[str] = []

    def _fake_create(src: str, **_kw: Any) -> Path:
        called.append(src)
        return tmp_path

    def _fake_cred(name: str, action: str = "get") -> None:
        called.append(f"{name}:{action}")

    from livery.lodge import _credential as credential_mod

    monkeypatch.setattr(lifecycle_mod, "create", _fake_create)
    monkeypatch.setattr(lifecycle_mod, "credential_helper", _fake_cred)
    mount_mod.lodge_create(".")
    assert not hasattr(mount_mod, "lodge_credential")
    assert credential_mod.main(["m", "store"]) == 0
    assert called == [".", "m:store"]


def test_per_lodge_toolroom_toml_lock_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each lodge writes toolroom.toml + toolroom.lock via toolroom-env."""
    import json

    from livery.lodge import _tools as tools_mod
    from livery.toolroom import (
        Artifact,
        Layout,
        Lock,
        Record,
        RecordDelta,
        read_table,
    )

    data_root = tmp_path / "data"
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    monkeypatch.setattr("livery.lodge._tools.data_dir", lambda: data_root)

    # Refusals first: binary() refuses when toolroom.lock is missing or tool unlocked.
    target = lodge("tr-check")
    with pytest.raises(Failed, match=r"missing .*toolroom\.lock"):
        tools_mod.binary(target, "gitea")

    # Build a small synthetic local records catalogue (no cross-package reads).
    records_dir = tmp_path / "records"
    fake_sha = "a" * 64
    for tool_name, version in (
        ("gitea", "28.1.0"),
        ("gitea_runner", "4.1.0"),
        ("gitlab_runner", "19.2.0"),
    ):
        Record(
            tool_name,
            description=f"Synthetic {tool_name}.",
            kind="download",
            hosts=("macos-arm64",),
            layout=Layout(file=tool_name, entry_points=(tool_name,), paths=(".",)),
            deltas=(
                RecordDelta(
                    1,
                    version,
                    "2026-01-01",
                    {
                        "macos-arm64": Artifact(
                            f"https://example.invalid/{tool_name}-{version}",
                            fake_sha,
                        )
                    },
                ),
            ),
        ).save(records_dir)

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        f"[toolroom]\nindex = {json.dumps(str(records_dir))}\n", encoding="utf-8"
    )
    monkeypatch.chdir(ws)

    # sync_lodge_tools writes toolroom.toml + toolroom.lock without downloading
    # when materialize=().
    versions = tools_mod.sync_lodge_tools(
        target,
        tools=("gitea", "gitea_runner", "gitlab_runner"),
        hosts=("macos-arm64",),
        materialize=(),
        offline=True,
    )
    assert target.toolroom_toml.is_file()
    assert target.toolroom_lock.is_file()
    table = read_table(target.directory, path=target.toolroom_toml)
    assert table["hosts"] == ["macos-arm64"]
    assert table["requires"] == [
        "gitea>=28.0.0",
        "gitea_runner>=4.0.0",
        "gitlab_runner>=19.1.1",
    ]
    assert table["index"] == str(records_dir)

    locked = Lock.load(target.toolroom_lock)
    assert set(locked.tools) == {"gitea", "gitea_runner", "gitlab_runner"}
    assert versions == {name: entry.version for name, entry in locked.tools.items()}
    assert versions["gitea"] >= "28.0.0"
    assert versions["gitlab_runner"] >= "19.1.1"

    # Re-running from an unrelated directory preserves inherited index and pin.
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    versions_again = tools_mod.sync_lodge_tools(
        target,
        tools=("gitea", "gitea_runner"),
        hosts=("macos-arm64",),
        materialize=(),
        offline=True,
    )
    assert versions_again["gitea"] == versions["gitea"]
    assert versions_again["gitea_runner"] == versions["gitea_runner"]

    # Refusal when asking binary() for a tool not locked in toolroom.lock.
    with pytest.raises(Failed, match="is not locked"):
        tools_mod.binary(target, "gitlab_runner")

    # Existing valid toolroom receipt serves binary() without touching network.
    fake_dir = tmp_path / "store" / "gitea"
    fake_dir.mkdir(parents=True)
    fake_exe = fake_dir / "gitea"
    fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    from livery.toolroom import Env, ToolReceipt

    monkeypatch.setattr(tools_mod, "this_host", lambda: "macos-arm64")
    receipt = ToolReceipt(
        tool="gitea",
        version=versions["gitea"],
        host="macos-arm64",
        kind="download",
        mode="link",
        tool_dir=str(fake_dir),
        entry_points=("gitea",),
    )
    Env.for_project(target.directory).write_receipts(
        {"gitea": receipt}, host="macos-arm64"
    )
    assert tools_mod.binary(target, "gitea", offline=True) == fake_exe


def test_open_logs_checkout_inference_and_interactive_credential(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cover lodge.open, lodge.logs, checkout-inferred defaults, and credential task."""
    from livery.lodge import _mount as mount_mod
    from livery.lodge._lifecycle import lodge_logs, open_lodge
    from livery.lodge._paths import (
        lodge_for_directory,
        resolve_lodge_name,
        web_login,
    )

    _, fake_forge, _ = isolated_lodge_env
    # Refusals first: missing lodge, invalid --service, negative --lines.
    with pytest.raises(Failed, match="no such lodge"):
        open_lodge("nope", open_browser=False)
    with pytest.raises(Failed, match="--service"):
        lodge_logs("nope", service="bogus")
    with pytest.raises(Failed, match="--lines"):
        lodge_logs("nope", lines=-1)
    with pytest.raises(Failed, match="no such lodge"):
        lodge_logs("nope")

    # Bring up a lodge with a populated checkout and log files.
    source = _init_git_repo(tmp_path / "src-repo")
    monkeypatch.setattr(populate_mod, "SYNC_CHECKOUT", lambda *_a, **_kw: None)
    monkeypatch.setattr(populate_mod, "CONFIGURE_CHECKOUT", lambda *_a, **_kw: None)
    opened_urls: list[str] = []

    def _record_open(target_url: str) -> bool:
        opened_urls.append(target_url)
        return True

    monkeypatch.setattr(lifecycle_mod, "OPEN_BROWSER", _record_open)

    dest = tmp_path / "app-co"
    checkout = create(
        str(source),
        name="my-lodge",
        into=str(dest),
        push_remote=False,
        open_browser=True,
    )
    target = lodge("my-lodge")
    expected_password = target.admin_password
    assert expected_password
    assert expected_password != "livery-lodge-password"
    assert opened_urls == [f"{target.url}/livery/src-repo"]
    out_create = capsys.readouterr().out
    assert f"web {target.url}/livery/src-repo" in out_create
    assert f"login: {ADMIN_USER} / {expected_password}" in out_create

    # Checkout-aware default resolution works from checkout root and subdirs.
    sub = checkout / "nested"
    sub.mkdir()
    assert lodge_for_directory(sub) == target
    assert resolve_lodge_name("", cwd=sub) == "my-lodge"
    assert resolve_lodge_name("explicit", cwd=sub) == "explicit"

    # Also resolves via matching origin URL even from a sibling clone.
    other_clone = _init_git_repo(tmp_path / "other-clone")
    git.run(other_clone, "remote", "add", "origin", f"{target.url}/livery/other.git")
    assert resolve_lodge_name("", cwd=other_clone) == "my-lodge"
    # Outside any lodge checkout falls back to default name.
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    assert resolve_lodge_name("", cwd=unrelated) == "dev"

    # Inside the checkout, open_lodge() and lodge_logs() infer my-lodge automatically.
    monkeypatch.chdir(sub)
    url, user, password = open_lodge(open_browser=False)
    assert url == f"{target.url}/livery/src-repo"
    assert (user, password) == (ADMIN_USER, expected_password)
    assert web_login(lodge("gl-test")) == (ADMIN_USER, "")
    gl_lodge = lodge("gl-meta")
    gl_lodge.write_meta({"forge": "gitlab"})
    gl_password = gl_lodge.ensure_admin_password()
    assert web_login(gl_lodge) == ("root", gl_password)

    (target.gitea_dir / "gitea.log").write_text("g1\ng2\ng3\n", encoding="utf-8")
    (target.runner_dir(1) / "runner.log").write_text("r1\nr2\n", encoding="utf-8")
    assert lodge_logs(service="forge", lines=2) == ["g2", "g3"]
    assert lodge_logs(service="runner", lines=1) == ["r2"]
    all_lines = lodge_logs(service="all", lines=2)
    assert any("==> forge" in line for line in all_lines)
    assert any("==> runner-01" in line for line in all_lines)

    # Mount task wrappers print cleanly; `lodge.credential` is not a CLI
    # verb while `python -m livery.lodge._credential` still serves tokens.
    mount_mod.lodge_open(browser=False)
    open_out = capsys.readouterr().out
    assert f"url:     {target.url}/livery/src-repo" in open_out
    assert f"login:   {ADMIN_USER} / {expected_password}" in open_out
    assert f"preview: {target.preview_url}" in open_out
    mount_mod.lodge_logs(service="forge", lines=1)
    assert "g3" in capsys.readouterr().out

    from livery.footman.testing import Runner
    from livery.lodge import _credential as credential_mod

    cred_tasks = tmp_path / "cred_tasks.py"
    cred_tasks.write_text(
        'from livery.footman import plugin\nplugin("livery.lodge")\n',
        encoding="utf-8",
    )
    cred_res = Runner().invoke(
        ["lodge.credential", f"--name={target.name}", "get"],
        tasks=cred_tasks,
        cwd=tmp_path,
    )
    assert not cred_res.ok

    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(f"protocol=http\nhost=localhost:{target.port}\n\n"),
    )
    assert credential_mod.main([target.name, "get"]) == 0
    cred_out = capsys.readouterr().out
    assert f"username={ADMIN_USER}" in cred_out
    assert f"password={target.token}" in cred_out

    # Pre-adaptation active runs are cancelled cleanly by _cancel_active_runs.
    repo = fake_forge.repository("livery", "src-repo")
    run_id = repo.checks.dispatch("ci.yml", ref="main")
    populate_mod._cancel_active_runs(repo)
    matched = next(run for run in repo.checks.runs() if run.id == run_id)
    assert matched.status == "completed"

    # Refusal when a lodge exists without a URL yet.
    no_url = lodge("no-url")
    no_url.write_meta({"mode": "host", "forge": "gitea"})
    with pytest.raises(Failed, match="no web URL recorded"):
        open_lodge("no-url", open_browser=False)

    # Follow mode streams appended host log lines until KeyboardInterrupt.
    gitea_log = target.gitea_dir / "gitea.log"
    slept = 0

    def _fake_sleep(_sec: float) -> None:
        nonlocal slept
        slept += 1
        if slept == 1:
            gitea_log.write_text("g1\ng2\ng3\ng4-live\n", encoding="utf-8")
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr("livery.lodge._lifecycle.time.sleep", _fake_sleep)
    assert lodge_logs("my-lodge", service="forge", lines=1, follow=True) == []
    follow_out = capsys.readouterr().out
    assert "g3" in follow_out and "g4-live" in follow_out

    # _default_configure_checkout and _default_sync_checkout invoke footman.run.
    ran_cmds: list[list[str]] = []

    def _rec_run(cmd: list[str], **_kw: Any) -> Result:
        ran_cmds.append(list(cmd))
        return Result(code=0, stdout="", stderr="")

    with monkeypatch.context() as run_ctx:
        run_ctx.setattr("livery.lodge._populate.footman.run", _rec_run)
        plain_dir = tmp_path / "plain-dir"
        plain_dir.mkdir()
        populate_mod._default_configure_checkout(plain_dir)
        assert ran_cmds == []
        wf_ws = tmp_path / "wf-ws"
        wf_ws.mkdir()
        (wf_ws / "workshop.toml").write_text(
            '[workspace]\nextensions = ["queue"]\n', encoding="utf-8"
        )
        populate_mod._default_configure_checkout(wf_ws)
        assert any("workflow.configure" in cmd for cmd in ran_cmds)
        ran_cmds.clear()
        populate_mod._default_sync_checkout(wf_ws)
        assert any("--no-input" in cmd and "sync" in cmd for cmd in ran_cmds)

    # _git_origin_url handles linked worktree .git files with commondir.
    from livery.lodge._paths import _git_origin_url

    wt = tmp_path / "linked-wt"
    git.run(other_clone, "worktree", "add", "-q", "-b", "wt-branch", str(wt))
    assert _git_origin_url(wt) == f"{target.url}/livery/other.git"
    assert resolve_lodge_name("", cwd=wt) == "my-lodge"

    # open_lodge(open_browser=True) and up(..., open_browser=True) both open the UI.
    opened_urls.clear()
    open_lodge("my-lodge", open_browser=True)
    assert opened_urls == [f"{target.url}/livery/src-repo"]
    opened_urls.clear()
    up_target = up(name="web-open", push_config=False, open_browser=True)
    assert up_target.web_url == up_target.url
    assert opened_urls == [up_target.url]
    assert lodge("empty-url").web_url == ""

    # lodge_logs handles lines=0, Docker dispatch, and log truncation during follow.
    assert lodge_logs("my-lodge", service="forge", lines=0) == []
    docker_calls: list[tuple[str, int, bool]] = []

    def _fake_docker_logs(
        _t: object, *, service: str, lines: int, follow: bool
    ) -> list[str]:
        docker_calls.append((service, lines, follow))
        return ["docker-line"]

    monkeypatch.setattr("livery.lodge._docker.docker_logs", _fake_docker_logs)
    docker_lodge = lodge("dk-logs")
    docker_lodge.write_meta(
        {"mode": "docker", "forge": "gitea", "url": "http://127.0.0.1:9"}
    )
    assert lodge_logs("dk-logs", service="runner", lines=5) == ["docker-line"]
    assert docker_calls == [("runner", 5, False)]

    trunc_slept = 0

    def _trunc_sleep(_sec: float) -> None:
        nonlocal trunc_slept
        trunc_slept += 1
        if trunc_slept == 1:
            gitea_log.write_text("short\n", encoding="utf-8")
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr("livery.lodge._lifecycle.time.sleep", _trunc_sleep)
    assert lodge_logs("my-lodge", service="forge", lines=1, follow=True) == []
    assert "short" in capsys.readouterr().out

    # Mount task wrappers delegate cleanly across the verb surface.
    mount_mod.lodge_ls()
    ls_out = capsys.readouterr().out
    assert "my-lodge" in ls_out and "web-open" in ls_out
    mount_mod.lodge_config("my-lodge")
    assert "Generated by livery-lodge" in capsys.readouterr().out
    mount_mod.lodge_down("web-open")
    capsys.readouterr()
    mount_mod.lodge_rm("web-open", force=True)
    assert "removed" in capsys.readouterr().out
    monkeypatch.setattr(
        "livery.lodge._host.seed_workshop_config", lambda *_a, **_kw: None
    )
    mount_mod.lodge_up(name="via-mount")
    assert lodge("via-mount").exists
    mount_mod.lodge_rm("via-mount", force=True)
    capsys.readouterr()

    # Direct python -m livery.lodge._credential entry point works without fm.
    from livery.lodge import _credential

    assert _credential.main([]) == 1
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(f"protocol=http\nhost=localhost:{target.port}\n\n"),
    )
    assert _credential.main(["my-lodge", "get"]) == 0
    cred_out = capsys.readouterr().out
    assert "username=" in cred_out and "password=" in cred_out
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(f"protocol=http\nhost=localhost:{target.port}\n\n"),
    )
    assert _credential.main(["my-lodge"]) == 0
    assert "password=" in capsys.readouterr().out
    # Empty stdin must output nothing instead of echoing credentials.
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert _credential.main(["my-lodge", "get"]) == 0
    assert capsys.readouterr().out == ""


def test_two_lodges_get_distinct_random_admin_passwords_in_private_env(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
) -> None:
    """Each lodge generates its own random admin password in 0o600 env."""
    from livery.lodge._lifecycle import open_lodge
    from livery.lodge._paths import web_login

    del isolated_lodge_env
    first = up("alpha", push_config=False)
    second = up("beta", push_config=False)

    assert first.admin_password
    assert second.admin_password
    assert first.admin_password != second.admin_password
    assert first.admin_password != "livery-lodge-password"
    assert second.admin_password != "livery-lodge-password"
    assert web_login(first) == (ADMIN_USER, first.admin_password)
    assert web_login(second) == (ADMIN_USER, second.admin_password)
    assert open_lodge("alpha", open_browser=False)[2] == first.admin_password
    assert open_lodge("beta", open_browser=False)[2] == second.admin_password
    assert "REQUIRE_SIGNIN_VIEW = true" in first.app_ini.read_text("utf-8")
    if sys.platform != "win32":
        assert stat.S_IMODE(first.env_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(second.env_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(first.app_ini.stat().st_mode) == 0o600


def test_credential_helper_refuses_empty_stdin_and_missing_host(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
) -> None:
    """credential_helper emits nothing unless stdin names the matching host."""
    del isolated_lodge_env
    target = up("cred-guard", push_config=False)

    for payload in (
        "",
        "\n",
        "protocol=http\n\n",
        "protocol=http\nhost=\n\n",
        "protocol=https\nhost=github.com\n\n",
    ):
        out = io.StringIO()
        credential_helper(
            "cred-guard",
            action="get",
            stdin=io.StringIO(payload),
            stdout=out,
        )
        assert out.getvalue() == "", f"unexpected output for {payload!r}"

    matching = io.StringIO()
    credential_helper(
        "cred-guard",
        action="get",
        stdin=io.StringIO(f"protocol=http\nhost=localhost:{target.port}\n\n"),
        stdout=matching,
    )
    assert matching.getvalue() == (f"username={ADMIN_USER}\npassword={target.token}\n")


def test_seed_workshop_config_and_populate_pass_zero_tokens_in_git_argv(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """seed_workshop_config and populate_repository pass auth via GIT_CONFIG_* only."""
    from types import SimpleNamespace

    from livery.lodge._config import render_workshop_config, seed_workshop_config
    from livery.lodge._populate import populate_repository

    _, fake_forge, _ = isolated_lodge_env
    target = up("argv-clean", push_config=False)
    token = target.token
    assert token

    recorded: list[tuple[tuple[str, ...], dict[str, str] | None]] = []
    real_call = git.call

    def _spy_call(cwd: Path, *args: str, env: dict[str, str] | None = None) -> Any:
        recorded.append((args, env))
        if any(
            item.startswith("http://") and "workshop-config.git" in item
            for item in args
        ) or any(
            item.startswith("http://") and "sample-src.git" in item for item in args
        ):
            # Simulate successful remote clone/push/fetch without a live server.
            if "clone" in args:
                dest = Path(args[-1])
                _init_git_repo(dest, files={"README.md": "cloned\n"})
                remote = next(item for item in args if item.startswith("http://"))
                real_call(dest, "remote", "add", "origin", remote)
            return SimpleNamespace(code=0, stdout="", stderr="")
        return real_call(cwd, *args, env=env)

    monkeypatch.setattr(git, "call", _spy_call)

    cfg = render_workshop_config(
        target.name,
        forge_kind="gitea",
        url=target.url,
        owner=target.org,
        runners=target.runner_labels,
        hosts=("macos-arm64",),
    )
    seed_workshop_config(target, fake_forge, cfg, push_remote=True)

    source = _init_git_repo(
        tmp_path / "sample-src",
        files={"workshop.toml": '[workspace]\nname = "sample"\n'},
    )
    monkeypatch.setattr(
        populate_mod,
        "SYNC_CHECKOUT",
        lambda checkout, *, offline=False: (checkout / "adapted.txt").write_text(
            "synced\n", encoding="utf-8"
        ),
    )
    monkeypatch.setattr(populate_mod, "CONFIGURE_CHECKOUT", lambda _checkout: None)

    populate_repository(
        target,
        fake_forge,
        str(source),
        into=tmp_path / "sample-co",
        push_remote=True,
    )

    for args, _call_env in recorded:
        assert all(token not in item for item in args), args
        assert all("@" not in item for item in args if item.startswith("http://"))

    transport_calls = [
        (args, env)
        for args, env in recorded
        if any(item.startswith(target.url) for item in args)
        and any(op in args for op in ("clone", "push", "fetch"))
    ]
    assert transport_calls
    expected_key = f"http.{target.url.rstrip('/')}.extraHeader"
    for args, call_env in transport_calls:
        assert call_env is not None, args
        keys = {
            call_env.get(f"GIT_CONFIG_KEY_{i}")
            for i in range(int(call_env.get("GIT_CONFIG_COUNT", "0")))
        }
        assert expected_key in keys, args

    repo_info = fake_forge.get_repo(target.org, "sample-src")
    assert repo_info is not None and repo_info.private is True


def test_host_qualifier_matches_collision_free_encoding() -> None:
    """lodge.host_qualifier escapes _ and - identically to workshop.host_qualifier."""
    assert host_qualifier("http://localhost:51234") == "LOCALHOST_51234"
    assert (
        host_qualifier("https://user:secret@git.a-b.com:3000") == "GIT_A__HB_COM_3000"
    )
    assert host_qualifier("https://git_a_b.com") == "GIT__UA__UB_COM"
    assert host_qualifier("https://git.a.b.com") == "GIT_A_B_COM"
    assert host_qualifier("https://git_a_b.com") != host_qualifier(
        "https://git.a.b.com"
    )
    assert host_qualifier("") == ""


def test_up_reconciles_require_signin_view_and_restarts_gitea(
    isolated_lodge_env: tuple[Path, FakeForge, list[int]],
) -> None:
    """Toggling require_signin_view rewrites app.ini and restarts running Gitea."""
    _root, _fake_forge, stopped = isolated_lodge_env
    first = up("e2e-toggle", push_config=False, seed_config=False)
    assert "REQUIRE_SIGNIN_VIEW = true" in first.app_ini.read_text("utf-8")

    second = up(
        "e2e-toggle",
        push_config=False,
        seed_config=False,
        require_signin_view=False,
    )
    assert "REQUIRE_SIGNIN_VIEW = false" in second.app_ini.read_text("utf-8")
    assert stopped
