"""Hermetic branch-and-statement coverage tests for lodge core helpers."""

from __future__ import annotations

import errno
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

import livery.footman as footman
from livery.footman import Failed, Result
from livery.lodge import _lifecycle as lifecycle_mod
from livery.lodge import _mount as mount_mod
from livery.lodge import _paths as paths_mod
from livery.lodge import _preview as preview_mod
from livery.lodge import _proc as proc_mod
from livery.lodge import _runners as runners_mod
from livery.lodge import _sweep as sweep_mod
from livery.lodge._paths import host_qualifier, lodge, lodge_for_directory
from livery.lodge._runners import RunnerSpec, parse_runners


def test_sweep_empty_and_missing_dirs(tmp_path: Path) -> None:
    """Cover _dir_bytes missing dir and report_lodges empty/missing branches."""
    assert sweep_mod._dir_bytes(tmp_path / "missing") == 0

    # Neither envs/ nor cache/ exists.
    home = tmp_path / "lodge-home"
    home.mkdir()
    assert sweep_mod.report_lodges(home) == []

    # envs/ exists with only a stray directory (no lodge.toml) and cache/ is empty.
    (home / "envs" / "stray").mkdir(parents=True)
    (home / "cache").mkdir(parents=True)
    (home / "cache" / "empty.bin").write_bytes(b"")
    assert sweep_mod.report_lodges(home) == []


def test_mount_lodge_open_prints_deployed_targets_and_preview_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cover _mount.lodge_open deployed target listing and preview=True omission."""
    data_root = tmp_path / "data"
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    target = lodge("open-cov")
    target.write_meta(
        {
            "name": "open-cov",
            "mode": "host",
            "forge": "gitea",
            "url": "http://localhost:51001",
            "preview_port": 51002,
        }
    )
    target.write_secrets({"ADMIN_PASSWORD": "pw"})
    manifest_dir = target.deploys_dir / ".manifests" / "demo"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "site.json").write_text(
        json.dumps({"name": "site", "kind": "site", "timestamp": "2026-01-01"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(lifecycle_mod, "OPEN_BROWSER", lambda _u: True)
    mount_mod.lodge_open("open-cov", browser=False, preview=False)
    out = capsys.readouterr().out
    assert "preview: http://localhost:51002" in out
    assert "deploy:  demo/site (site) -> http://localhost:51002/demo/site/" in out

    mount_mod.lodge_open("open-cov", browser=False, preview=True)
    out_preview = capsys.readouterr().out
    assert "preview:" not in out_preview
    assert "deploy:  demo/site (site) ->" in out_preview


def test_preview_edge_cases_and_static_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover _preview manifest edge cases, static index.html, and busy port fallback."""
    data_root = tmp_path / "data"
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    target = lodge("pv-cov")
    target.write_meta(
        {
            "name": "pv-cov",
            "mode": "host",
            "forge": "gitea",
            "url": "http://localhost:51010",
            "preview_port": 51011,
        }
    )

    # _render_root_index when .manifests directory does not exist at all.
    empty_root = tmp_path / "no-manifests"
    empty_root.mkdir()
    assert b"No targets deployed yet" in preview_mod._render_root_index(empty_root)

    # Directory named *.json under .manifests is skipped in both functions.
    manifests_root = target.deploys_dir / ".manifests"
    (manifests_root / "repo" / "subdir.json").mkdir(parents=True)
    # Valid manifest without preview_url derives URL from target.preview_url.
    (manifests_root / "repo" / "docs.json").write_text(
        json.dumps({"name": "docs", "kind": "site", "files_written": 2}),
        encoding="utf-8",
    )
    items = preview_mod.list_deployed_targets(target)
    assert len(items) == 1
    assert items[0].url == "http://localhost:51011/repo/docs/"
    assert b"repo/docs" in preview_mod._render_root_index(target.deploys_dir)

    # Also cover manifest with no preview_url when target has no preview_port.
    no_port = lodge("pv-noport")
    no_port.write_meta({"name": "pv-noport", "mode": "host", "forge": "gitea"})
    m2 = no_port.deploys_dir / ".manifests" / "repo"
    m2.mkdir(parents=True)
    (m2 / "docs.json").write_text(
        json.dumps({"name": "docs", "kind": "site"}),
        encoding="utf-8",
    )
    assert preview_mod.list_deployed_targets(no_port)[0].url == ""

    # _PreviewHandler serves static index.html at / when root/index.html exists.
    static_root = tmp_path / "static-root"
    static_root.mkdir()
    (static_root / "index.html").write_text("<h1>custom index</h1>", encoding="utf-8")
    # A bind that asks the resolver for a name can block for 35 seconds.
    monkeypatch.setattr(
        "socket.getfqdn", lambda name="": pytest.fail(f"looked up {name!r}")
    )
    srv = preview_mod.make_preview_server(static_root)
    srv_port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv_port}/", timeout=5) as resp:
            assert resp.status == 200
            assert b"custom index" in resp.read()
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)

    # start_preview falls back to free_port when requested port is already in use.
    monkeypatch.setattr(preview_mod, "ALIVE", lambda _pid: False)
    monkeypatch.setattr(preview_mod, "HEALTHY", lambda _url: True)
    monkeypatch.setattr(preview_mod, "port_in_use", lambda _p, host="127.0.0.1": True)
    monkeypatch.setattr(preview_mod, "free_port", lambda: 59991)
    monkeypatch.setattr(preview_mod, "SPAWN", lambda *_a, **_kw: 41234)
    url, port, pid = preview_mod.start_preview(target, port=51011)
    assert (url, port, pid) == ("http://localhost:59991", 59991, 41234)


def test_runners_platform_and_network_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cover RunnerSpec.docker_platform, unsupported host arch, and network probes."""
    host_spec = RunnerSpec(kind="host", arch="macos-arm64", emulated=False, raw="host")
    assert host_spec.docker_platform == ""
    arm_spec = RunnerSpec(
        kind="container",
        arch="linux-arm64",
        emulated=False,
        raw="container:linux-arm64",
    )
    assert arm_spec.docker_platform == "linux/arm64"
    other_spec = RunnerSpec(
        kind="container", arch="linux-riscv64", emulated=True, raw="container:other"
    )
    assert other_spec.docker_platform == ""

    with pytest.raises(Failed, match="unsupported host runner arch"):
        parse_runners("host:linux-x64", native_host="macos-arm64")

    # _host_docker_internal_resolves True and False.
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_kw: [])
    assert runners_mod._host_docker_internal_resolves() is True

    def _boom_addrinfo(*_a: Any, **_kw: Any) -> list[Any]:
        raise OSError("dns failure")

    monkeypatch.setattr(socket, "getaddrinfo", _boom_addrinfo)
    assert runners_mod._host_docker_internal_resolves() is False

    # _can_bind_host True and False.
    assert runners_mod._can_bind_host("127.0.0.1") is True

    class _FailSocket:
        def __enter__(self) -> _FailSocket:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def bind(self, _addr: Any) -> None:
            raise OSError("cannot bind")

    monkeypatch.setattr(socket, "socket", lambda *_a, **_kw: _FailSocket())
    assert runners_mod._can_bind_host("198.51.100.1") is False

    # _discover_docker_bridge_ip error and empty output branches.
    monkeypatch.setattr(
        "livery.lodge._runners.shutil.which", lambda _n: "/usr/bin/docker"
    )
    monkeypatch.setattr(
        "livery.lodge._runners.footman.run",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="no daemon"),
    )
    assert runners_mod._discover_docker_bridge_ip() == ""

    monkeypatch.setattr(
        "livery.lodge._runners.footman.run",
        lambda *_a, **_kw: Result(code=0, stdout="   \n", stderr=""),
    )
    assert runners_mod._discover_docker_bridge_ip() == ""


def test_paths_edge_cases_and_git_origin_inference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover host_qualifier, _write_private_text, meta/secrets, and git origin."""
    # host_qualifier with empty hostname & empty/non-empty netloc.
    assert host_qualifier("http:///only-path") == ""
    assert host_qualifier("http://user@/") == "USER_"

    # _write_private_text on win32 and error cleanup path.
    monkeypatch.setattr(sys, "platform", "win32")
    win_file = tmp_path / "win-secret.txt"
    paths_mod._write_private_text(win_file, "secret\n")
    assert win_file.read_text("utf-8") == "secret\n"

    def _fail_replace(_src: Any, _dst: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        paths_mod._write_private_text(tmp_path / "fail.txt", "boom")
    # Temporary file was cleaned up on exception.
    assert not list(tmp_path.glob(".fail.txt.*.tmp"))
    monkeypatch.undo()

    # Lodge properties: toolroom_dir, corrupt meta, secret comments, password.
    data_root = tmp_path / "data"
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    assert lodge_for_directory(tmp_path) is None

    target = lodge("paths-cov")
    assert target.toolroom_dir == target.directory / ".toolroom"
    target.directory.mkdir(parents=True)
    target.meta_file.write_text("[[corrupt\n", encoding="utf-8")
    assert target.meta() == {}

    target.env_file.write_text(
        "# comment line\n\nFORGE_TOKEN=tok1\nADMIN_PASSWORD=keepme\n",
        encoding="utf-8",
    )
    assert target.secrets() == {"FORGE_TOKEN": "tok1", "ADMIN_PASSWORD": "keepme"}
    assert target.ensure_admin_password() == "keepme"

    # _git_origin_url edge cases:
    # 1. .git file without "gitdir:" prefix.
    non_gitdir = tmp_path / "non-gitdir"
    non_gitdir.mkdir()
    (non_gitdir / ".git").write_text("not a gitdir pointer\n", encoding="utf-8")
    assert paths_mod._git_origin_url(non_gitdir) == ""

    # 2. .git file whose read_text raises OSError.
    unreadable_git = tmp_path / "unreadable-git"
    unreadable_git.mkdir()
    dot_git_unreadable = unreadable_git / ".git"
    dot_git_unreadable.write_text("gitdir: /nowhere\n", encoding="utf-8")
    orig_read_text = Path.read_text

    def _read_text_fail_dot_git(self: Path, *a: Any, **kw: Any) -> str:
        if self == dot_git_unreadable.resolve():
            raise OSError("unreadable .git")
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", _read_text_fail_dot_git)
    assert paths_mod._git_origin_url(unreadable_git) == ""
    monkeypatch.setattr(Path, "read_text", orig_read_text)

    # 3. .git file with gitdir: and NO commondir, and NO config file.
    wt_no_common = tmp_path / "wt-no-common"
    wt_no_common.mkdir()
    gitdir_plain = tmp_path / "gitdir-plain"
    gitdir_plain.mkdir()
    (wt_no_common / ".git").write_text(f"gitdir: {gitdir_plain}\n", encoding="utf-8")
    assert paths_mod._git_origin_url(wt_no_common) == ""

    # 4. .git file with unreadable commondir and unreadable config.
    wt_bad_common = tmp_path / "wt-bad-common"
    wt_bad_common.mkdir()
    gd_bad = tmp_path / "gd-bad"
    gd_bad.mkdir()
    commondir_file = gd_bad / "commondir"
    commondir_file.write_text("..\n", encoding="utf-8")
    config_bad = gd_bad / "config"
    config_bad.write_text(
        '[remote "origin"]\n\turl = http://localhost:1234/a/b\n', encoding="utf-8"
    )
    (wt_bad_common / ".git").write_text(f"gitdir: {gd_bad}\n", encoding="utf-8")

    def _read_text_fail_common_and_cfg(self: Path, *a: Any, **kw: Any) -> str:
        if self in (commondir_file.resolve(), config_bad.resolve()):
            raise OSError("cannot read")
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", _read_text_fail_common_and_cfg)
    assert paths_mod._git_origin_url(wt_bad_common) == ""
    monkeypatch.setattr(Path, "read_text", orig_read_text)

    # 5. .git/config with [remote "origin"] containing fetch= but NO url=.
    no_url_repo = tmp_path / "no-url-repo"
    (no_url_repo / ".git").mkdir(parents=True)
    (no_url_repo / ".git" / "config").write_text(
        '[remote "origin"]\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n',
        encoding="utf-8",
    )
    assert paths_mod._git_origin_url(no_url_repo) == ""

    # lodge_for_directory edge cases:
    # - checkout.resolve() raises OSError
    # - origin URL has no scheme/netloc (git@...)
    # - origin URL has scheme/netloc but matches no lodge (incl. empty url)
    l1 = lodge("l1")
    l1.write_meta(
        {"name": "l1", "mode": "host", "forge": "gitea", "checkout": "/some/path"}
    )
    l2 = lodge("l2")
    l2.write_meta(
        {
            "name": "l2",
            "mode": "host",
            "forge": "gitea",
            "url": "http://localhost:52000",
        }
    )

    ssh_repo = tmp_path / "ssh-repo"
    (ssh_repo / ".git").mkdir(parents=True)
    (ssh_repo / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = git@github.com:org/repo.git\n',
        encoding="utf-8",
    )
    orig_resolve = Path.resolve

    def _resolve_fail_checkout(self: Path, strict: bool = False) -> Path:
        if str(self) == "/some/path":
            raise OSError("unresolvable")
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _resolve_fail_checkout)
    assert lodge_for_directory(ssh_repo) is None

    other_http = tmp_path / "other-http"
    (other_http / ".git").mkdir(parents=True)
    (other_http / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = http://localhost:59999/org/repo.git\n',
        encoding="utf-8",
    )
    assert lodge_for_directory(other_http) is None


def test_proc_windows_stop_removal_and_purge_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover _proc win32 paths, SIGTERM/SIGKILL, remove_tree, and purge_cache."""
    # 1. spawn_detached on win32.
    captured_popen: dict[str, Any] = {}

    class _DummyPopen:
        pid = 7777

        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            captured_popen["argv"] = argv
            captured_popen["kwargs"] = kwargs

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(proc_mod, "_windows_git_bash_dirs", lambda _p: [])
    monkeypatch.setattr(subprocess, "Popen", _DummyPopen)
    pid = proc_mod.spawn_detached(
        ["echo", "hi"], cwd=tmp_path, log=tmp_path / "win.log"
    )
    assert pid == 7777
    assert "creationflags" in captured_popen["kwargs"]

    # 2. removal_blocker & hand_back_command & _owner on win32.
    assert proc_mod.removal_blocker(tmp_path) == ""
    assert "close each program" in proc_mod.hand_back_command(tmp_path)
    assert proc_mod._owner(str(tmp_path)).startswith("uid ")

    # 3. _unlink PermissionError retry on win32.
    readonly = tmp_path / "ro.txt"
    readonly.write_text("x", encoding="utf-8")
    unlink_calls = [0]
    chmod_calls: list[tuple[str, int]] = []

    def _flaky_unlink(p: str) -> None:
        unlink_calls[0] += 1
        if unlink_calls[0] == 1:
            raise PermissionError("read-only")
        os.unlink(p)

    monkeypatch.setattr(proc_mod, "UNLINK", _flaky_unlink)
    monkeypatch.setattr(
        os,
        "chmod",
        lambda p, mode: chmod_calls.append((str(p), mode)),
    )
    proc_mod._unlink(str(readonly))
    assert unlink_calls[0] == 2
    assert chmod_calls == [(str(readonly), stat.S_IWRITE)]

    # 4. stop() on win32 when timeout expires without dying.
    monkeypatch.setattr(footman, "alive", lambda _pid: True)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: None)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    assert proc_mod.stop(8888, timeout=0.0) is False

    # Force POSIX platform for SIGTERM / SIGKILL stop() branches.
    monkeypatch.undo()
    monkeypatch.setattr(sys, "platform", "linux")
    sigkill = int(getattr(signal, "SIGKILL", 9))
    monkeypatch.setattr(signal, "SIGKILL", sigkill, raising=False)
    monkeypatch.setattr(proc_mod, "_reap_if_child", lambda _p: None)
    monkeypatch.setattr(footman, "alive", lambda _p: True)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    def _kill_lookup_err(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", _kill_lookup_err)
    assert proc_mod.stop(9001, timeout=0.05) is True

    signals_sent: list[int] = []

    def _kill_second_lookup(_pid: int, sig: int) -> None:
        signals_sent.append(sig)
        if sig == sigkill:
            raise ProcessLookupError

    monkeypatch.setattr(os, "kill", _kill_second_lookup)
    assert proc_mod.stop(9002, timeout=0.0) is True
    assert signals_sent == [signal.SIGTERM, sigkill]

    signals_sent.clear()
    alive_checks = [0]

    def _alive_until_sigkill(_pid: int) -> bool:
        alive_checks[0] += 1
        return alive_checks[0] < 2

    monkeypatch.setattr(footman, "alive", _alive_until_sigkill)
    monkeypatch.setattr(os, "kill", lambda _pid, sig: signals_sent.append(sig))
    assert proc_mod.stop(9003, timeout=0.0) is True
    assert signals_sent == [signal.SIGTERM, sigkill]
    monkeypatch.undo()

    # 6. removal_blocker POSIX: parent/child blocked, unlisted, _owner KeyError.
    tree = tmp_path / "blocker-tree"
    child = tree / "sub"
    child.mkdir(parents=True)

    if sys.platform != "win32":
        import pwd

        monkeypatch.setattr(os, "access", lambda p, _m: Path(p) != tree.parent)
        msg_parent = proc_mod.removal_blocker(tree)
        assert "belongs to" in msg_parent and str(tree.parent) in msg_parent

        monkeypatch.setattr(os, "access", lambda p, _m: Path(p) != child)
        msg_child = proc_mod.removal_blocker(tree)
        assert "belongs to" in msg_child and str(child) in msg_child

        # _owner falls back to "uid N" when pwd.getpwuid raises KeyError.
        def _raise_keyerror(_uid: int) -> Any:
            raise KeyError("unknown uid")

        monkeypatch.setattr(pwd, "getpwuid", _raise_keyerror)
        assert proc_mod._owner(str(tree)).startswith("uid ")

        # os.walk onerror populates unlisted.
        monkeypatch.setattr(os, "access", lambda _p, _m: True)

        def _walk_with_error(_p: Path, onerror: Any = None, **_kw: Any) -> list[Any]:
            if onerror is not None:
                onerror(OSError(errno.EACCES, "Permission denied", str(child)))
            return []

        monkeypatch.setattr(os, "walk", _walk_with_error)
        assert "cannot be listed" in proc_mod.removal_blocker(tree)
    monkeypatch.undo()

    # 7. remove_tree: rmdir != ENOTEMPTY and rmdir ENOTEMPTY leaving path behind.
    stuck1 = tmp_path / "stuck1"
    stuck1.mkdir()
    monkeypatch.setattr(
        os,
        "rmdir",
        lambda p: (_ for _ in ()).throw(OSError(errno.EACCES, "denied", str(p))),
    )
    stayed1 = proc_mod.remove_tree(stuck1)
    assert len(stayed1) == 1 and "denied" in stayed1[0]

    stuck2 = tmp_path / "stuck2"
    stuck2.mkdir()
    monkeypatch.setattr(
        os,
        "rmdir",
        lambda p: (_ for _ in ()).throw(OSError(errno.ENOTEMPTY, "not empty", str(p))),
    )
    stayed2 = proc_mod.remove_tree(stuck2)
    assert len(stayed2) == 1 and str(stuck2) in stayed2[0]
    monkeypatch.undo()

    # 8. purge_cache fails when a cache directory has a blocker.
    data_root = tmp_path / "purge-data"
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    (data_root / "lodge" / "cache" / "uv").mkdir(parents=True)
    monkeypatch.setattr(proc_mod, "removal_blocker", lambda _p: "locked by root")
    with pytest.raises(Failed, match="locked by root"):
        proc_mod.purge_cache()
