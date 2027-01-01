"""Unit tests for VFS TOML helpers, is_host_bound, and standalone contract loading."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from livery.workshop_sdk import (
    DirEntry,
    ExecRequest,
    ExecResult,
    LogLevel,
    Package,
    Query,
    SdkError,
    TOMLDecodeError,
    bind_host,
    extract_dotted_toml,
    find_workspace_root,
    is_host_bound,
    load_standalone_contract,
    parse_toml_text,
    read_toml_section,
)
from livery.workshop_sdk._standalone import (
    _default_cache_root,
    _git_remote_url,
    _host_qualifier,
    _parse_remote_target,
    _resolve_git_dir,
)
from livery.workshop_sdk.testing import MemoryHost


def test_is_host_bound_and_vfs_toml_helpers() -> None:
    assert is_host_bound() is False

    assert parse_toml_text('[project]\nname = "demo"\n') == {
        "project": {"name": "demo"}
    }
    bad_text: Any = 123
    with pytest.raises(SdkError) as bad_err:
        parse_toml_text(bad_text)
    assert bad_err.value.code == "invalid_payload"

    with pytest.raises(TOMLDecodeError):
        parse_toml_text("not = [valid")

    assert extract_dotted_toml({"a": 1}, "") == (True, {"a": 1})
    assert extract_dotted_toml({"a": 1}, "a.b") == (False, None)
    assert extract_dotted_toml({"a": {"b.c": 7}}, "a.b.c") == (True, 7)
    assert extract_dotted_toml({"a": {"b": 7}}, "a.c") == (False, None)
    assert extract_dotted_toml({"a": {"b": 7}}, "x") == (False, None)

    host = MemoryHost(
        files={
            "pyproject.toml": (
                '[project]\nname = "acme"\n[tool.uv."a.b"]\nflag = true\n'
            ),
            "broken.toml": "invalid = [",
        }
    )
    with host.bind():
        assert is_host_bound() is True
        assert read_toml_section("pyproject.toml") == {
            "project": {"name": "acme"},
            "tool": {"uv": {"a.b": {"flag": True}}},
        }
        assert read_toml_section("pyproject.toml", "project.name") == "acme"
        assert read_toml_section("pyproject.toml", "tool.uv.a.b.flag") is True
        assert (
            read_toml_section("pyproject.toml", "project.missing", default="fb") == "fb"
        )
        assert read_toml_section("absent.toml", "project", default={}) == {}

        bad_sec: Any = 99
        with pytest.raises(SdkError) as sec_err:
            read_toml_section("pyproject.toml", bad_sec)
        assert sec_err.value.code == "invalid_payload"

        with pytest.raises(TOMLDecodeError):
            read_toml_section("broken.toml")

    assert is_host_bound() is False

    class _CustomTomlHost:
        def __init__(self) -> None:
            self._inner = MemoryHost()

        def read_file(self, relpath: str) -> bytes | None:
            return self._inner.read_file(relpath)

        def list_dir(self, relpath: str) -> tuple[DirEntry, ...]:
            return self._inner.list_dir(relpath)

        def answer(
            self,
            query: str,
            target: str,
            *,
            payload: Mapping[str, Any] | None = None,
        ) -> Any:
            return self._inner.answer(query, target, payload=payload)

        def exec_tool(self, request: ExecRequest) -> ExecResult:
            return self._inner.exec_tool(request)

        def log(self, level: LogLevel, message: str) -> None:
            self._inner.log(level, message)

        def read_series(self, series: str) -> tuple[Mapping[str, Any], ...]:
            return self._inner.read_series(series)

        def write_series(
            self,
            series: str,
            rows: Mapping[str, Mapping[str, Any]],
            *,
            message: str,
        ) -> None:
            self._inner.write_series(series, rows, message=message)

        def ask(self, subject: Package | Path, query: Query[Any]) -> Any:
            return self._inner.ask(subject, query)

        def read_toml_section(
            self, relpath: str, section: str = "", *, default: Any = None
        ) -> Any:
            return ("delegated", relpath, section, default)

    custom = _CustomTomlHost()
    assert custom.read_file("x") is None
    assert custom.list_dir(".") == ()
    assert custom.answer("q", ".") is None
    assert custom.exec_tool(ExecRequest(("echo",))).exit_code == 0
    custom.log("info", "msg")
    assert custom.read_series("s") == ()
    custom.write_series("s", {}, message="m")
    with bind_host(custom):
        assert read_toml_section("packages/a/pyproject.toml", "project", default=9) == (
            "delegated",
            "packages/a/pyproject.toml",
            "project",
            9,
        )
        with pytest.raises(SdkError) as root_err:
            read_toml_section(".", "project")
        assert root_err.value.code == "invalid_path"


def test_find_workspace_root_walks_packages_and_nested_trees(tmp_path: Path) -> None:
    bad_start: Any = ""
    with pytest.raises(SdkError) as err:
        find_workspace_root(bad_start)
    assert err.value.code == "invalid_payload"

    isolated = tmp_path / "no_ws" / "sub"
    isolated.mkdir(parents=True)
    # Walk from tmp_path when no ancestor has workshop.toml (tmp_path is under /tmp).
    assert find_workspace_root(str(isolated)) is None

    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "workshop.toml").write_text('[workspace]\nname = "repo"\n', encoding="utf-8")
    pkg = ws / "packages" / "alpha"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text('description = "alpha"\n', encoding="utf-8")
    src_file = pkg / "src" / "mod.py"
    src_file.parent.mkdir(parents=True)
    src_file.write_text("x = 1\n", encoding="utf-8")

    deep_pkg = ws / "packages" / "extensions" / "beta"
    deep_pkg.mkdir(parents=True)
    (deep_pkg / "workshop.toml").write_text('description = "beta"\n', encoding="utf-8")

    assert find_workspace_root(str(ws)) == str(ws)
    assert find_workspace_root(str(pkg)) == str(ws)
    assert find_workspace_root(str(src_file)) == str(ws)
    assert find_workspace_root(str(deep_pkg)) == str(ws)

    # A workspace checked out inside another one is its own, wherever the
    # outer contract says packages live.
    inner = ws / ".claude" / "worktrees" / "feature"
    inner.mkdir(parents=True)
    (inner / "workshop.toml").write_text("[workspace]\n", encoding="utf-8")
    assert find_workspace_root(str(inner)) == str(inner)
    (ws / "workshop.toml").write_text(
        '[workspace]\npackage-roots = [".claude"]\n', encoding="utf-8"
    )
    assert find_workspace_root(str(inner)) == str(ws)
    assert find_workspace_root(str(pkg)) == str(pkg)
    (ws / "workshop.toml").write_text("[workspace", encoding="utf-8")
    assert find_workspace_root(str(pkg)) == str(ws)

    # Orphan package under packages/ with no enclosing root returns the package dir.
    orphan = tmp_path / "orphan" / "packages" / "solo"
    orphan.mkdir(parents=True)
    (orphan / "workshop.toml").write_text('name = "solo"\n', encoding="utf-8")
    assert find_workspace_root(str(orphan)) == str(orphan)


def test_git_dir_remote_url_and_qualifier_helpers(tmp_path: Path) -> None:
    assert _host_qualifier("github", "") == "GITHUB_COM"
    assert _host_qualifier("gitlab", "") == "GITLAB_COM"
    assert _host_qualifier("other", "") == ""
    assert _host_qualifier("", "https://token@localhost:3100/") == "LOCALHOST_3100"
    assert _host_qualifier("", "///") == ""

    assert _parse_remote_target("") is None
    assert _parse_remote_target("not-a-url") is None
    assert _parse_remote_target("https://localhost:3100/acme/demo.git") == (
        "LOCALHOST_3100",
        "acme",
    )
    assert _parse_remote_target("git@gitlab.example.com:2222/group/sub/demo.git") == (
        "GITLAB_EXAMPLE_COM_2222",
        "group/sub",
    )
    assert _parse_remote_target("git@github.com:liveryhq/livery.git") == (
        "GITHUB_COM",
        "liveryhq",
    )

    no_git = tmp_path / "nogit"
    no_git.mkdir()
    assert _resolve_git_dir(str(no_git)) is None
    assert _git_remote_url(str(no_git)) == ""

    # Regular .git directory without config and with config.
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    assert _git_remote_url(str(repo)) == ""
    (repo / ".git" / "config").write_text(
        '[core]\nrepositoryformatversion = 0\n[remote "upstream"]\nurl = x\n'
        '[remote "origin"]\nfetch = +refs/*\nurl = https://localhost:3000/org/app.git\n',
        encoding="utf-8",
    )
    assert _git_remote_url(str(repo)) == "https://localhost:3000/org/app.git"

    # Unreadable config directory in place of config file.
    bad_cfg_repo = tmp_path / "bad_cfg"
    (bad_cfg_repo / ".git").mkdir(parents=True)
    (bad_cfg_repo / ".git" / "config").write_bytes(b"")
    assert _git_remote_url(str(bad_cfg_repo)) == ""

    # Worktree .git file with relative gitdir + commondir.
    common = tmp_path / "common_git"
    wt_git = common / "worktrees" / "wt1"
    wt_git.mkdir(parents=True)
    (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
    (common / "config").write_text(
        '[remote "origin"]\nurl = https://github.com/acme/repo.git\n',
        encoding="utf-8",
    )
    wt = tmp_path / "wt1"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
    assert _resolve_git_dir(str(wt)) == str(common)

    # Worktree .git file with relative gitdir and empty/missing commondir target.
    wt2_git = tmp_path / "wt2_git"
    wt2_git.mkdir()
    (wt2_git / "commondir").write_text("\n", encoding="utf-8")
    wt2 = tmp_path / "wt2"
    wt2.mkdir()
    (wt2 / ".git").write_text("gitdir: ../wt2_git\n", encoding="utf-8")
    assert _resolve_git_dir(str(wt2)) == str(wt2_git)

    # Worktree .git file with commondir pointing to nonexistent directory.
    wt3_git = tmp_path / "wt3_git"
    wt3_git.mkdir()
    (wt3_git / "commondir").write_text("/nonexistent/common/path\n", encoding="utf-8")
    wt3 = tmp_path / "wt3"
    wt3.mkdir()
    (wt3 / ".git").write_text(f"gitdir: {wt3_git}\n", encoding="utf-8")
    assert _resolve_git_dir(str(wt3)) == str(wt3_git)

    # Invalid .git file (no gitdir: prefix and missing target).
    bad_wt = tmp_path / "bad_wt"
    bad_wt.mkdir()
    (bad_wt / ".git").write_text("not-a-gitdir\n", encoding="utf-8")
    assert _resolve_git_dir(str(bad_wt)) is None
    (bad_wt / ".git").write_text("gitdir: /does/not/exist\n", encoding="utf-8")
    assert _resolve_git_dir(str(bad_wt)) is None


def test_git_unreadable_files_and_default_cache_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        _default_cache_root({"WORKSHOP_CONFIG_CACHE_DIR": "/custom"}, "") == "/custom"
    )
    assert _default_cache_root({}, "/explicit") == os.path.join(
        "/explicit", "workshop-config"
    )
    assert _default_cache_root({"FOOTMAN_DATA_DIR": "/fm"}, "") == os.path.join(
        "/fm", "workshop-config"
    )
    assert _default_cache_root({"XDG_DATA_HOME": "/xdg"}, "") == os.path.join(
        "/xdg", "footman", "workshop-config"
    )
    assert _default_cache_root({}, "").endswith(
        os.path.join("footman", "workshop-config")
    )

    # Simulate OSError when opening .git file, commondir, or git config.
    wt = tmp_path / "err_wt"
    wt_git = tmp_path / "err_wt_git"
    wt.mkdir()
    wt_git.mkdir()
    dot_git = wt / ".git"
    dot_git.write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
    commondir = wt_git / "commondir"
    commondir.write_text("..\n", encoding="utf-8")
    cfg = wt_git / "config"
    cfg.write_text('[remote "origin"]\nurl = x\n', encoding="utf-8")

    real_open = open

    def fail_dot_git(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file) == str(dot_git):
            raise OSError("boom")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fail_dot_git)
    assert _resolve_git_dir(str(wt)) is None

    def fail_commondir(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file) == str(commondir):
            raise OSError("boom")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fail_commondir)
    assert _resolve_git_dir(str(wt)) == str(wt_git)

    def fail_cfg(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file) == str(cfg):
            raise OSError("boom")
        return real_open(file, *args, **kwargs)

    direct_repo = tmp_path / "direct_err_repo"
    (direct_repo / ".git").mkdir(parents=True)
    direct_cfg = direct_repo / ".git" / "config"
    direct_cfg.write_text('[remote "origin"]\nurl = x\n', encoding="utf-8")

    def fail_direct_cfg(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file) == str(direct_cfg):
            raise OSError("boom")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fail_cfg)
    assert _git_remote_url(str(wt)) == ""
    monkeypatch.setattr("builtins.open", fail_direct_cfg)
    assert _git_remote_url(str(direct_repo)) == ""


def test_load_standalone_contract_merges_defaults_and_enforced(tmp_path: Path) -> None:
    bad_root: Any = ""
    with pytest.raises(SdkError) as err_empty:
        load_standalone_contract(bad_root)
    assert err_empty.value.code == "invalid_path"

    with pytest.raises(SdkError) as err_missing:
        load_standalone_contract(str(tmp_path / "missing"))
    assert err_missing.value.code == "invalid_path"

    broken_ws = tmp_path / "broken"
    broken_ws.mkdir()
    (broken_ws / "workshop.toml").write_text("bad = [", encoding="utf-8")
    with pytest.raises(SdkError) as err_parse:
        load_standalone_contract(str(broken_ws))
    assert err_parse.value.code == "invalid_payload"

    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    (ws / ".git" / "config").write_text(
        '[remote "origin"]\nurl = http://localhost:3100/acme/sub/app.git\n',
        encoding="utf-8",
    )
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "app"\n'
        '[forge]\nkind = "gitea"\nurl = "http://localhost:3100"\nowner = "acme"\n'
        "[ssh]\nport = 2222\n[ssh.nested]\nkeep = 1\n"
        '[deploy]\nmode = "normal"\n',
        encoding="utf-8",
    )

    cache_dir = tmp_path / "cache"
    org_cfg = cache_dir / "LOCALHOST_3100" / "acme" / "workshop-config" / "config.toml"
    org_cfg.parent.mkdir(parents=True)
    org_cfg.write_text(
        '[defaults.ssh]\nhost = "deploy.example.com"\nport = 22\n'
        "[defaults.ssh.nested]\nadded = 2\n"
        "[defaults.extra]\nflag = true\n"
        '[enforced.deploy]\nmode = "local"\n'
        "[enforced.ssh.nested]\nkeep = 99\n"
        '[enforced.new_key]\nval = "enforced"\n',
        encoding="utf-8",
    )

    merged = load_standalone_contract(
        str(ws),
        environ={"WORKSHOP_CONFIG_CACHE_DIR": str(cache_dir)},
    )
    assert merged["ssh"]["host"] == "deploy.example.com"
    assert merged["ssh"]["port"] == 2222
    assert merged["ssh"]["nested"] == {"keep": 99, "added": 2}
    assert merged["extra"] == {"flag": True}
    assert merged["deploy"] == {"mode": "local"}
    assert merged["new_key"] == {"val": "enforced"}

    # Flat config.toml fallback under WORKSHOP_CONFIG_CACHE_DIR and resilience.
    flat_cache = tmp_path / "flat_cache"
    flat_cache.mkdir()
    (flat_cache / "config.toml").write_text(
        '[enforced.deploy]\nmode = "off"\n', encoding="utf-8"
    )
    no_remote_ws = tmp_path / "no_remote"
    no_remote_ws.mkdir()
    (no_remote_ws / "workshop.toml").write_text(
        '[workspace]\nname = "plain"\n[forge]\nkind = "other"\n',
        encoding="utf-8",
    )
    flat_merged = load_standalone_contract(
        str(no_remote_ws),
        environ={"WORKSHOP_CONFIG_CACHE_DIR": str(flat_cache)},
    )
    assert flat_merged["deploy"] == {"mode": "off"}

    # Corrupt cached config.toml falls back open rather than crashing standalone read.
    bad_cache = tmp_path / "bad_cache"
    bad_cache.mkdir()
    (bad_cache / "config.toml").write_text("corrupt = [", encoding="utf-8")
    fallback_merged = load_standalone_contract(
        str(no_remote_ws),
        environ={"WORKSHOP_CONFIG_CACHE_DIR": str(bad_cache)},
    )
    assert fallback_merged["workspace"]["name"] == "plain"

    # Workspace without forge table or remote and without flat config returns raw data.
    empty_cache = tmp_path / "empty_cache"
    empty_cache.mkdir()
    plain_ws = tmp_path / "plain_ws"
    plain_ws.mkdir()
    (plain_ws / "workshop.toml").write_text(
        '[workspace]\nname = "bare"\n[forge]\nkind = "github"\nowner = "other"\n',
        encoding="utf-8",
    )
    bare_merged = load_standalone_contract(
        str(plain_ws),
        environ={},
        data_dir=str(empty_cache),
    )
    assert bare_merged["workspace"]["name"] == "bare"

    # Workspace without any [forge] table and with WORKSHOP_CONFIG_CACHE_DIR pointing
    # to an empty directory (no flat config.toml), then a defaults-only config.toml.
    noforge_ws = tmp_path / "noforge_ws"
    noforge_ws.mkdir()
    (noforge_ws / "workshop.toml").write_text(
        '[workspace]\nname = "noforge"\n',
        encoding="utf-8",
    )
    noforge_empty = load_standalone_contract(
        str(noforge_ws),
        environ={"WORKSHOP_CONFIG_CACHE_DIR": str(empty_cache)},
    )
    assert noforge_empty == {"workspace": {"name": "noforge"}}

    defaults_only_cache = tmp_path / "defaults_only_cache"
    defaults_only_cache.mkdir()
    (defaults_only_cache / "config.toml").write_text(
        '[defaults.cloudflare]\naccount-id = "acc-123"\n',
        encoding="utf-8",
    )
    defaults_only_merged = load_standalone_contract(
        str(noforge_ws),
        environ={"WORKSHOP_CONFIG_CACHE_DIR": str(defaults_only_cache)},
    )
    assert defaults_only_merged["cloudflare"] == {"account-id": "acc-123"}
