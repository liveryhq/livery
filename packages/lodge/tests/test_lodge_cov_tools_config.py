"""Hermetic branch-and-statement coverage tests for _tools, _config, and _populate."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery import git
from livery.footman import Failed, Result
from livery.forge import Capability, ForgeError
from livery.forge.testing import FakeForge
from livery.lodge import _config as config_mod
from livery.lodge import _populate as populate_mod
from livery.lodge import _tools as tools_mod
from livery.lodge._paths import ADMIN_USER, lodge


def _git_env() -> dict[str, str]:
    return {
        **dict(os.environ),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _init_repo(path: Path, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    env = _git_env()
    git.run(path, "init", "-q", "--initial-branch=main", env=env)
    for rel, content in (files or {"README.md": "hello\n"}).items():
        dst = path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    git.run(path, "add", "--all", env=env)
    git.run(path, "-c", "commit.gpgsign=false", "commit", "-qm", "init", env=env)
    return path


def _init_bare(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git.run(path, "init", "--bare", "-q", "--initial-branch=main", env=_git_env())
    return path


# --- _tools.py ---------------------------------------------------------------


def test_tools_paths_inheritance_render_and_write_if_changed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover _resolve_local_path, inheritance, render, and _write_if_changed."""
    base = tmp_path / "ws"
    base.mkdir()
    assert tools_mod._resolve_local_path("", base) == ""
    assert tools_mod._resolve_local_path("https://example.invalid/x", base) == (
        "https://example.invalid/x"
    )
    abs_dir = str((tmp_path / "abs-dir").resolve())
    assert tools_mod._resolve_local_path(abs_dir, base) == abs_dir
    assert tools_mod._resolve_local_path("rel/dir", base) == str(
        (base / "rel/dir").resolve()
    )

    # No enclosing workspace root.
    monkeypatch.setattr(tools_mod, "_nearest_toolroom_root", lambda _s=None: None)
    assert tools_mod._inherited_toolroom_settings(base) == {}
    monkeypatch.undo()

    # Corrupt workshop.toml -> TableError caught, returns {}.
    bad_ws = tmp_path / "bad-ws"
    bad_ws.mkdir()
    (bad_ws / "workshop.toml").write_text("[[corrupt\n", encoding="utf-8")
    assert tools_mod._inherited_toolroom_settings(bad_ws) == {}

    # Rich [toolroom] table with index, records, index-key, overrides, sources.
    rich_ws = tmp_path / "rich-ws"
    rich_ws.mkdir()
    (rich_ws / "workshop.toml").write_text(
        "[toolroom]\n"
        'index = "local-index"\n'
        'records = "https://example.invalid/records"\n'
        'index-key = "ed25519:abc"\n'
        'overrides = ["gitea=28.1.0"]\n'
        'sources = ["local-src", "", "https://example.invalid/src"]\n',
        encoding="utf-8",
    )
    inherited = tools_mod._inherited_toolroom_settings(rich_ws)
    assert inherited["index"] == str((rich_ws / "local-index").resolve())
    assert inherited["records"] == "https://example.invalid/records"
    assert inherited["index-key"] == "ed25519:abc"
    assert inherited["overrides"] == ["gitea=28.1.0"]
    assert inherited["sources"] == [
        str((rich_ws / "local-src").resolve()),
        "https://example.invalid/src",
    ]

    # render_toolroom_toml: empty hosts, unknown tool, overrides & sources.
    rendered = tools_mod.render_toolroom_toml(
        ["gitea", "custom_tool"],
        hosts=[],
        inherited=inherited,
    )
    assert "hosts =" not in rendered
    assert 'requires = ["gitea>=28.0.0", "custom_tool"]' in rendered
    assert 'overrides = ["gitea=28.1.0"]' in rendered
    assert "sources =" in rendered

    # _write_if_changed returns early when content is unchanged.
    out = tmp_path / "sub" / "same.toml"
    tools_mod._write_if_changed(out, rendered)
    mtime = out.stat().st_mtime_ns
    tools_mod._write_if_changed(out, rendered)
    assert out.stat().st_mtime_ns == mtime


def test_tools_sync_and_binary_materialization_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover sync_lodge_tools and binary() native, foreign, and error paths."""
    import functools
    import http.server
    import threading

    from livery.toolroom import (
        Artifact,
        Catalogue,
        Env,
        Home,
        Layout,
        Record,
        RecordDelta,
        Store,
    )

    data_root = tmp_path / "data"
    real_host = Store(Home(data_root / "toolroom")).host
    foreign_host = "macos-arm64" if real_host == "linux-x64" else "linux-x64"
    unsupported_host = "linux-arm64"
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    monkeypatch.setattr(tools_mod, "data_dir", lambda: data_root)
    monkeypatch.setattr(tools_mod, "this_host", lambda: real_host)

    target = lodge("tools-full")
    # Empty tools returns {} immediately.
    assert tools_mod.sync_lodge_tools(target, tools=(), hosts=(real_host,)) == {}

    # Serve a local synthetic artifact over loopback HTTP with real SHA256.
    artifacts_dir = tmp_path / "artifacts"
    artifacts_dir.mkdir()
    payload = b"#!/bin/sh\necho ok\n"
    sha = hashlib.sha256(payload).hexdigest()
    (artifacts_dir / "gitea-bin").write_bytes(payload)

    class _QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

    handler = functools.partial(_QuietHandler, directory=str(artifacts_dir))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv_port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        artifact_url = f"http://127.0.0.1:{srv_port}/gitea-bin"
        records_dir = tmp_path / "records"
        Record(
            "gitea",
            description="Synthetic gitea.",
            kind="download",
            hosts=(real_host, foreign_host),
            layout=Layout(file="gitea", entry_points=("gitea",), paths=(".",)),
            deltas=(
                RecordDelta(
                    1,
                    "28.1.0",
                    "2026-01-01",
                    {
                        real_host: Artifact(artifact_url, sha),
                        foreign_host: Artifact(artifact_url, sha),
                    },
                ),
            ),
        ).save(records_dir)

        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "workshop.toml").write_text(
            f"[toolroom]\nindex = {json.dumps(str(records_dir))}\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(ws)

        # Corrupt toolroom.toml falls back to workspace inheritance.
        target.directory.mkdir(parents=True, exist_ok=True)
        target.toolroom_toml.write_text("[[corrupt\n", encoding="utf-8")

        # Sync and materialize native tool (hits Store + Env.create path).
        versions = tools_mod.sync_lodge_tools(
            target,
            tools=("gitea",),
            hosts=(real_host, foreign_host),
            materialize=("gitea",),
            offline=False,
        )
        assert versions["gitea"] == "28.1.0"

        # Materialize with only a foreign-host tool -> native_names is empty.
        foreign_only = lodge("foreign-only")
        Record(
            "linux_tool",
            description="Foreign only.",
            kind="download",
            hosts=(foreign_host,),
            layout=Layout(
                file="linux_tool", entry_points=("linux_tool",), paths=(".",)
            ),
            deltas=(
                RecordDelta(
                    1,
                    "1.0.0",
                    "2026-01-01",
                    {foreign_host: Artifact(artifact_url, sha)},
                ),
            ),
        ).save(records_dir)
        tools_mod.sync_lodge_tools(
            foreign_only,
            tools=("linux_tool",),
            hosts=(foreign_host,),
            materialize=("linux_tool",),
            offline=False,
        )

        # Receipt matches version/host, but candidate file is missing.
        from livery.toolroom import ToolReceipt

        stale_receipt = ToolReceipt(
            tool="gitea",
            version="28.1.0",
            host=real_host,
            kind="download",
            mode="link",
            tool_dir=str(tmp_path / "gone-dir"),
            entry_points=("gitea",),
        )
        target_env = Env.for_project(target.directory)
        target_env.write_receipts({"gitea": stale_receipt}, host=real_host)
        rematerialized = tools_mod.binary(target, "gitea", offline=False)
        assert rematerialized.is_file()

        # Native binary() cache miss -> materializes via env.create.
        target_env.clear_receipts()
        native_path = tools_mod.binary(target, "gitea", offline=False)
        assert native_path.is_file()

        # binary() foreign-host path -> Store.supply returns path.
        foreign_path = tools_mod.binary(
            target, "gitea", host=foreign_host, offline=False
        )
        assert foreign_path.is_file()

        # Native binary() fails when env.create receipt has no entry points.
        target_env.clear_receipts()
        with monkeypatch.context() as mp:
            mp.setattr(
                Env, "create", lambda *_a, **_kw: [SimpleNamespace(receipt=None)]
            )
            with pytest.raises(Failed, match="declares no entry point executable"):
                tools_mod.binary(target, "gitea", offline=False)

        # Native binary() falls back to tool_dir/entry_points[0] when absent on disk.
        with monkeypatch.context() as mp:
            mp.setattr(
                Env,
                "create",
                lambda *_a, **_kw: [
                    SimpleNamespace(
                        receipt=ToolReceipt(
                            tool="gitea",
                            version="28.1.0",
                            host=real_host,
                            kind="download",
                            mode="link",
                            tool_dir=str(tmp_path / "mock-dir"),
                            entry_points=("gitea",),
                        )
                    )
                ],
            )
            assert (
                tools_mod.binary(target, "gitea", offline=False)
                == tmp_path / "mock-dir" / "gitea"
            )

        # _resolve_receipt_binary covers stamp, paths, tool_dir/bin, and hyphen names.
        from livery.toolroom import Stamp

        stamped_exe = tmp_path / "stamped" / "ssh-keygen"
        stamped_exe.parent.mkdir()
        stamped_exe.write_text("", encoding="utf-8")
        stamped_rec = ToolReceipt(
            tool="ssh_keygen",
            version="9.9",
            host=real_host,
            kind="system",
            mode="link",
            source="host",
            entry_points=("ssh-keygen",),
            stamp=Stamp(path=str(stamped_exe), size=0, mtime_ns=0),
        )
        assert (
            tools_mod._resolve_receipt_binary(stamped_rec, "ssh_keygen") == stamped_exe
        )

        bin_root = tmp_path / "nested-tool"
        (bin_root / "bin").mkdir(parents=True)
        for ep in ("ccmake", "cmake"):
            (bin_root / "bin" / ep).write_text("", encoding="utf-8")
        nested_rec = ToolReceipt(
            tool="cmake",
            version="4.5.1",
            host=real_host,
            kind="download",
            mode="path",
            tool_dir=str(bin_root),
            entry_points=("ccmake", "cmake"),
        )
        assert (
            tools_mod._resolve_receipt_binary(nested_rec, "cmake")
            == bin_root / "bin" / "cmake"
        )

        # binary() foreign-host path when deployment declares no entry points -> fails.
        with monkeypatch.context() as mp:
            mp.setattr(
                Catalogue,
                "deployment",
                lambda *_a, **_kw: SimpleNamespace(entry_points=()),
            )
            mp.setattr(
                Store,
                "supply",
                lambda *_a, **_kw: SimpleNamespace(tool_dir=tmp_path),
            )
            with pytest.raises(Failed, match="declares no entry point executable"):
                tools_mod.binary(target, "gitea", host=foreign_host, offline=False)

        # Foreign-host binary() fails for an unsupported host.
        with pytest.raises(
            Failed, match=rf"could not supply gitea@28\.1\.0 for {unsupported_host}"
        ):
            tools_mod.binary(target, "gitea", host=unsupported_host, offline=False)

        # binary() without toolroom.toml falls back to empty table and fails.
        no_toml = lodge("no-toml")
        no_toml.directory.mkdir(parents=True)
        no_toml.toolroom_lock.write_text(
            target.toolroom_lock.read_text("utf-8"), encoding="utf-8"
        )
        with pytest.raises(Failed, match="could not supply"):
            tools_mod.binary(no_toml, "gitea", offline=True)

        # binary() with corrupt toolroom.lock -> LockError caught -> fails.
        bad_lock = lodge("bad-lock")
        bad_lock.directory.mkdir(parents=True)
        bad_lock.toolroom_lock.write_text("[[broken\n", encoding="utf-8")
        with pytest.raises(Failed, match=r"invalid .*toolroom\.lock"):
            tools_mod.binary(bad_lock, "gitea")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# --- _config.py --------------------------------------------------------------


def test_config_render_cache_and_seed_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover _config edges: unknown OS, empty runners, git errors, clone/fetch."""
    data_root = tmp_path / "data"
    wc_cache = tmp_path / "wc-cache"
    monkeypatch.setenv("WORKSHOP_CONFIG_CACHE_DIR", str(wc_cache))
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)

    assert config_mod._os_family_of("freebsd") == ""
    assert config_mod._platform_runners_for_lodge([], []) == {}

    rendered = config_mod.render_workshop_config(
        "minimal",
        forge_kind="gitea",
        url="http://localhost:50000",
        owner="livery",
        runners=["custom-01"],
        hosts=["custom-arch"],
        local_root="",
        local_url="",
    )
    assert "[enforced.ci.platform-runners]" not in rendered
    assert "local-root =" not in rendered
    assert "local-url =" not in rendered

    # sync_local_workshop_config_cache init failure.
    target = lodge("cfg-cov")
    bare_root = tmp_path / "remotes"
    bare_wc = _init_bare(bare_root / "livery" / "workshop-config.git")
    target.write_meta(
        {
            "name": "cfg-cov",
            "mode": "host",
            "forge": "gitea",
            "url": bare_root.as_uri(),
            "org": "livery",
        }
    )
    target.write_secrets({"FORGE_TOKEN": "tok"})

    orig_git_call = git.call
    monkeypatch.setattr(
        git,
        "call",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="init boom"),
    )
    with pytest.raises(
        Failed, match="failed to initialise local workshop-config cache"
    ):
        config_mod.sync_local_workshop_config_cache(target, rendered)
    monkeypatch.setattr(git, "call", orig_git_call)

    # seed_workshop_config when forge.get_repo raises ForgeError.
    class _BrokenForge(FakeForge):
        def get_repo(self, owner: str, name: str) -> Any:
            del owner, name
            raise ForgeError("api down")

    with pytest.raises(Failed, match="could not ensure livery/workshop-config"):
        config_mod.seed_workshop_config(
            target, _BrokenForge(), rendered, push_remote=False
        )

    # seed_workshop_config push_remote=True against real bare repo:
    # 1. First call: empty bare repo -> clone, commit, push, clone cache_dir.
    fake_forge = FakeForge()
    cache_path = config_mod.seed_workshop_config(
        target, fake_forge, rendered, push_remote=True
    )
    assert (cache_path / "config.toml").read_text("utf-8") == rendered

    # 2. Identical config_toml: skips commit/push, fetches into cache_dir.
    cache_path2 = config_mod.seed_workshop_config(
        target, fake_forge, rendered, push_remote=True
    )
    assert cache_path2 == cache_path

    # 3. Clone fails (fallback to git init), then fetch fails -> local sync.
    def _git_clone_and_fetch_fail(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if "clone" in args:
            return Result(code=1, stdout="", stderr="cannot clone")
        if "fetch" in args:
            return Result(code=1, stdout="", stderr="cannot fetch")
        return orig_git_call(cwd, *args, **kwargs)

    monkeypatch.setattr(git, "call", _git_clone_and_fetch_fail)
    updated = rendered + "# tweak\n"
    cache_path3 = config_mod.seed_workshop_config(
        target, fake_forge, updated, push_remote=True
    )
    assert (cache_path3 / "config.toml").read_text("utf-8") == updated

    # 4. Cache dir absent and cache clone fails -> falls back to local sync.
    target2 = lodge("cfg-cov2")
    _init_bare(bare_root / "org2" / "workshop-config.git")
    target2.write_meta(
        {
            "name": "cfg-cov2",
            "mode": "host",
            "forge": "gitea",
            "url": bare_root.as_uri(),
            "org": "org2",
        }
    )
    target2.write_secrets({"FORGE_TOKEN": "tok"})
    clone_count = [0]

    def _fail_second_clone(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if "clone" in args:
            clone_count[0] += 1
            if clone_count[0] == 2:
                return Result(code=1, stdout="", stderr="cache clone failed")
        return orig_git_call(cwd, *args, **kwargs)

    monkeypatch.setattr(git, "call", _fail_second_clone)
    cache2 = config_mod.seed_workshop_config(
        target2, fake_forge, rendered, push_remote=True
    )
    assert (cache2 / "config.toml").is_file()

    # 5. Commit failure (not "nothing to commit") fails loudly.
    def _fail_commit(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if "commit" in args:
            return Result(code=1, stdout="", stderr="gpg exploded")
        return orig_git_call(cwd, *args, **kwargs)

    monkeypatch.setattr(git, "call", _fail_commit)
    with pytest.raises(Failed, match="could not commit workshop-config"):
        config_mod.seed_workshop_config(
            target, fake_forge, updated + "#2\n", push_remote=True
        )

    # 6. Push failure fails loudly.
    def _fail_push(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if "push" in args:
            return Result(code=1, stdout="", stderr="rejected")
        return orig_git_call(cwd, *args, **kwargs)

    monkeypatch.setattr(git, "call", _fail_push)
    with pytest.raises(Failed, match="could not push livery/workshop-config"):
        config_mod.seed_workshop_config(
            target, fake_forge, updated + "#3\n", push_remote=True
        )
    assert bare_wc.is_dir()


# --- _populate.py ------------------------------------------------------------


def test_populate_helpers_and_push_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover infer_repo_name, owners, _push_source_to_lodge, sync, cancel."""
    with pytest.raises(Failed, match="could not infer a repository name"):
        populate_mod.infer_repo_name("https://example.invalid/---")

    # collect_declared_owners edge cases: corrupt TOML, non-dict owners, non-list users.
    ws = tmp_path / "owners-ws"
    (ws / "packages" / "a").mkdir(parents=True)
    (ws / "packages" / "b").mkdir(parents=True)
    (ws / "packages" / "c").mkdir(parents=True)
    (ws / "workshop.toml").write_text("[[bad toml\n", encoding="utf-8")
    (ws / "packages" / "a" / "workshop.toml").write_text(
        'owners = "not-a-table"\n', encoding="utf-8"
    )
    (ws / "packages" / "b" / "workshop.toml").write_text(
        '[owners]\nusers = "not-a-list"\n', encoding="utf-8"
    )
    (ws / "packages" / "c" / "workshop.toml").write_text(
        '[owners]\nusers = ["", "alice", "alice", "bob"]\n', encoding="utf-8"
    )
    assert populate_mod.collect_declared_owners(ws) == ("alice", "bob")

    # _push_source_to_lodge local missing & non-git errors.
    with pytest.raises(Failed, match="source path does not exist"):
        populate_mod._push_source_to_lodge(
            str(tmp_path / "no-such"), "file:///tmp/x", lodge_name="p"
        )
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(Failed, match="source path is not a git repository"):
        populate_mod._push_source_to_lodge(str(plain), "file:///tmp/x", lodge_name="p")

    # _push_source_to_lodge URL and local push failures.
    src_repo = _init_repo(tmp_path / "src-repo")
    orig_git_call = git.call

    monkeypatch.setattr(
        git,
        "call",
        lambda *_a, **_kw: Result(code=1, stdout="", stderr="clone failed"),
    )
    with pytest.raises(Failed, match="could not mirror"):
        populate_mod._push_source_to_lodge(
            src_repo.as_uri(), "file:///tmp/dst", lodge_name="p"
        )

    def _fail_mirror_push(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if "push" in args:
            return Result(code=1, stdout="", stderr="push boom")
        return orig_git_call(cwd, *args, **kwargs)

    monkeypatch.setattr(git, "call", _fail_mirror_push)
    with pytest.raises(Failed, match="could not push branches from mirror"):
        populate_mod._push_source_to_lodge(
            src_repo.as_uri(), "file:///tmp/dst", lodge_name="p"
        )
    with pytest.raises(Failed, match="could not push branches from"):
        populate_mod._push_source_to_lodge(
            str(src_repo), "file:///tmp/dst", lodge_name="p"
        )

    def _fail_tags_push(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if "push" in args and "refs/tags/*:refs/tags/*" in args:
            return Result(code=1, stdout="", stderr="tags boom")
        if "push" in args:
            return Result(code=0, stdout="", stderr="")
        return orig_git_call(cwd, *args, **kwargs)

    monkeypatch.setattr(git, "call", _fail_tags_push)
    with pytest.raises(Failed, match="could not push tags from"):
        populate_mod._push_source_to_lodge(
            str(src_repo), "file:///tmp/dst", lodge_name="p"
        )
    monkeypatch.setattr(git, "call", orig_git_call)

    # _default_sync_checkout: offline retry succeeds, and final failure raises Failed.
    run_calls: list[list[str]] = []

    def _retry_sync(cmd: list[str], **_kw: Any) -> Result:
        run_calls.append(list(cmd))
        if "--offline" in cmd:
            return Result(code=1, stdout="", stderr="offline miss")
        return Result(code=0, stdout="ok", stderr="")

    monkeypatch.setattr("livery.lodge._populate.footman.run", _retry_sync)
    populate_mod._default_sync_checkout(src_repo, offline=True)
    assert len(run_calls) == 2
    assert "--offline" in run_calls[0] and "--offline" not in run_calls[1]

    monkeypatch.setattr(
        "livery.lodge._populate.footman.run",
        lambda *_a, **_kw: Result(code=2, stdout="", stderr="sync boom"),
    )
    with pytest.raises(Failed, match="workflow sync in lodge checkout"):
        populate_mod._default_sync_checkout(src_repo, offline=False)

    # _default_configure_checkout: without and with workshop.toml.
    cfg_calls: list[list[str]] = []

    def _record_cfg(cmd: list[str], **_kw: Any) -> Result:
        cfg_calls.append(list(cmd))
        return Result(code=0, stdout="", stderr="")

    monkeypatch.setattr("livery.lodge._populate.footman.run", _record_cfg)
    populate_mod._default_configure_checkout(src_repo)
    assert cfg_calls == []
    (src_repo / "workshop.toml").write_text('name = "x"\n', encoding="utf-8")
    populate_mod._default_configure_checkout(src_repo)
    assert len(cfg_calls) == 1 and "workflow.configure" in cfg_calls[0]

    # _cancel_active_runs: no checks attr, and mixed completed/queued runs.
    populate_mod._cancel_active_runs(object())
    cancelled: list[int] = []
    fake_repo = SimpleNamespace(
        checks=SimpleNamespace(
            runs=lambda: [
                SimpleNamespace(id=1, status="completed"),
                SimpleNamespace(id=2, status="queued"),
            ],
            cancel_run=lambda run_id, force=True: cancelled.append(run_id),
        )
    )
    populate_mod._cancel_active_runs(fake_repo)
    assert cancelled == [2]


def test_populate_repository_full_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover populate_repository URL, errors, reuse, push_remote, adaptation."""
    data_root = tmp_path / "data"
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)

    bare_root = tmp_path / "bare-forge"
    bare_repo = _init_bare(bare_root / "livery" / "demo.git")

    target = lodge("pop-cov")
    target.write_meta(
        {
            "name": "pop-cov",
            "mode": "host",
            "forge": "gitea",
            "url": bare_root.as_uri(),
            "org": "livery",
        }
    )
    target.write_secrets({"FORGE_TOKEN": "tok"})

    fake_forge = FakeForge()

    # Direct populate_repository refusals for bad source / non-empty into.
    with pytest.raises(Failed, match="source path does not exist"):
        populate_mod.populate_repository(
            target,
            fake_forge,
            str(tmp_path / "missing"),
            into=tmp_path / "out",
            push_remote=False,
        )
    plain = tmp_path / "plain-dir"
    plain.mkdir()
    with pytest.raises(Failed, match="source path is not a git repository"):
        populate_mod.populate_repository(
            target, fake_forge, str(plain), into=tmp_path / "out", push_remote=False
        )

    src = _init_repo(
        tmp_path / "demo",
        files={
            "workshop.toml": f'[owners]\nusers = ["{ADMIN_USER}", "alice"]\n',
            "README.md": "hello\n",
        },
    )
    non_empty = tmp_path / "non-empty"
    non_empty.mkdir()
    (non_empty / "file.txt").write_text("hi", encoding="utf-8")
    with pytest.raises(Failed, match="already exists and is not empty"):
        populate_mod.populate_repository(
            target, fake_forge, str(src), into=non_empty, push_remote=False
        )

    # ForgeError on get_repo/create_repo.
    class _ErrForge(FakeForge):
        def get_repo(self, owner: str, name: str) -> Any:
            del owner, name
            raise ForgeError("boom")

    with pytest.raises(Failed, match="could not ensure livery/demo"):
        populate_mod.populate_repository(
            target, _ErrForge(), str(src), into=tmp_path / "out-err", push_remote=False
        )

    # URL source + push_remote=True + dirty sync -> commit, push, update-ref.
    configured: list[Path] = []
    monkeypatch.setattr(populate_mod, "CONFIGURE_CHECKOUT", configured.append)

    def _sync_makes_dirty(checkout: Path, *, offline: bool = False) -> None:
        del offline
        (checkout / "adapted.txt").write_text("workflow adapted\n", encoding="utf-8")

    monkeypatch.setattr(populate_mod, "SYNC_CHECKOUT", _sync_makes_dirty)
    checkout1 = populate_mod.populate_repository(
        target,
        fake_forge,
        src.as_uri(),
        into=tmp_path / "checkout-url",
        repo_name="demo",
        push_remote=True,
    )
    assert (checkout1 / "adapted.txt").is_file()
    assert configured == [checkout1]
    assert bare_repo.is_dir()

    # Reuse existing checkout + clean sync + forge lacking optional capabilities.
    class _MinimalForge(FakeForge):
        def supports(self, capability: Capability) -> bool:
            if capability in ("ci_secrets", "admin_users"):
                return False
            return super().supports(capability)

    monkeypatch.setattr(populate_mod, "SYNC_CHECKOUT", lambda _p, offline=False: None)
    checkout_reused = populate_mod.populate_repository(
        target,
        _MinimalForge(),
        str(src),
        into=checkout1,
        repo_name="demo",
        push_remote=False,
    )
    assert checkout_reused == checkout1

    # Clone with -b fallback (first clone -b fails, second without -b succeeds)
    # and detached HEAD active_branch="" during adaptation push.
    orig_git_call = git.call
    clone_attempts = [0]

    def _clone_retry(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if "clone" in args and "-b" in args:
            clone_attempts[0] += 1
            return Result(code=1, stdout="", stderr="no such branch")
        return orig_git_call(cwd, *args, **kwargs)

    monkeypatch.setattr(git, "call", _clone_retry)
    monkeypatch.setattr(
        populate_mod,
        "SYNC_CHECKOUT",
        lambda p, offline=False: (p / "f2.txt").write_text("x", encoding="utf-8"),
    )
    monkeypatch.setattr(
        git,
        "current_branch",
        lambda _p: "nonexistent-branch" if clone_attempts[0] == 0 else "",
    )
    checkout_retry = populate_mod.populate_repository(
        target,
        fake_forge,
        str(src),
        into=tmp_path / "checkout-retry",
        repo_name="demo",
        push_remote=True,
    )
    assert clone_attempts[0] == 1
    assert (checkout_retry / "f2.txt").is_file()
    monkeypatch.undo()
    monkeypatch.setattr("livery.lodge._paths.data_dir", lambda: data_root)
    monkeypatch.setattr(populate_mod, "CONFIGURE_CHECKOUT", lambda _p: None)

    # Error paths: push_remote=True clone failure, push_remote=False clone failure,
    # adaptation commit failure, adaptation push failure.
    def _fail_clone(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if "clone" in args:
            return Result(code=1, stdout="", stderr="clone err")
        return orig_git_call(cwd, *args, **kwargs)

    monkeypatch.setattr(git, "call", _fail_clone)
    with pytest.raises(Failed, match="could not clone"):
        populate_mod.populate_repository(
            target,
            fake_forge,
            str(src),
            into=tmp_path / "fail-c1",
            repo_name="demo",
            push_remote=True,
        )
    with pytest.raises(Failed, match="could not clone"):
        populate_mod.populate_repository(
            target,
            fake_forge,
            str(src),
            into=tmp_path / "fail-c2",
            repo_name="demo",
            push_remote=False,
        )

    def _fail_adapt_commit(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if "commit" in args:
            return Result(code=1, stdout="", stderr="commit err")
        return orig_git_call(cwd, *args, **kwargs)

    monkeypatch.setattr(git, "call", _fail_adapt_commit)
    monkeypatch.setattr(
        populate_mod,
        "SYNC_CHECKOUT",
        lambda p, offline=False: (p / "dirty-fail.txt").write_text(
            "x", encoding="utf-8"
        ),
    )
    with pytest.raises(Failed, match="adaptation commit failed"):
        populate_mod.populate_repository(
            target,
            fake_forge,
            str(src),
            into=checkout1,
            repo_name="demo",
            push_remote=False,
        )
    (checkout1 / "dirty-fail.txt").unlink(missing_ok=True)
    git.run(checkout1, "reset", "-q", "HEAD", env=_git_env())

    def _fail_adapt_push(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if "push" in args and "HEAD" in args:
            return Result(code=1, stdout="", stderr="push adapt err")
        return orig_git_call(cwd, *args, **kwargs)

    monkeypatch.setattr(git, "call", _fail_adapt_push)
    monkeypatch.setattr(
        populate_mod,
        "SYNC_CHECKOUT",
        lambda p, offline=False: (p / "dirty-push.txt").write_text(
            "x", encoding="utf-8"
        ),
    )
    with pytest.raises(Failed, match="could not push adaptation commit"):
        populate_mod.populate_repository(
            target,
            fake_forge,
            str(src),
            into=checkout1,
            repo_name="demo",
            push_remote=True,
        )
