"""Quarantined remote snapshots, tree-only reads, and active process leases.

Refusals and edge cases come first: non-git roots, stale/dead leases, own PID
filtering, and exception cleanup. Then real-git proofs against bare origins and
linked worktrees verifying zero leftover packs, zero blob downloads on tree-only
metadata reads, zero config mutation, and clean local/remote writes.
"""

from __future__ import annotations

import atexit
import importlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from git_seeds import (
    clone as _clone,
)
from git_seeds import (
    repos_fixture,  # noqa: F401
)
from git_seeds import (
    run_git as _git,
)
from git_seeds import (
    store_of as _store,
)
from livery import git
from livery.git import _objects, _ops
from livery.git import _store as store_module


def _object_files(repo_root: Path) -> set[Path]:
    """Every file currently inside *repo_root*'s common git objects directory."""
    with _objects.opened(repo_root) as repo:
        objs = Path(os.path.abspath(repo.object_store.path))
    return {p.relative_to(objs) for p in objs.rglob("*") if p.is_file()}


# --- refusals and edge cases first --------------------------------------------


def test_quarantine_and_leases_handle_non_git_directories_cleanly(
    tmp_path: Path,
) -> None:
    bare_dir = tmp_path / "not-a-repo"
    bare_dir.mkdir()
    store = _store(bare_dir)
    with git.remote_snapshot(store, quarantine=True):
        found = git.read(store, git.NAMESPACE + "metrics")
        assert found.failed
        snap = store_module._snapshot(store)
        assert snap is not None and snap.quarantine is None
    assert _ops._common_git_dir(bare_dir) is None
    assert git.acquire_active_lease(bare_dir, tmp_path / "cache") is None
    assert git.other_active_leases(bare_dir, tmp_path / "cache") == []


def test_active_leases_detect_live_siblings_ignore_self_and_prune_stale_pids(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, work = repos
    cache = tmp_path / "cache"
    # No lease directory yet -> empty.
    assert git.other_active_leases(work, cache) == []

    # Acquire own lease: own PID is never reported as another active session.
    own = git.acquire_active_lease(work, cache)
    assert own is not None and own.is_file()
    assert own.read_text(encoding="utf-8").strip() == str(os.getpid())
    assert git.other_active_leases(work, cache) == []

    # Unrelated prefix and malformed suffix files are ignored.
    lease_dir = cache / "git-active"
    common = _ops._common_git_dir(work)
    assert common is not None
    prefix = _ops._lease_prefix(common)
    (lease_dir / "deadbeefdeadbeef-99999").write_text("99999", encoding="utf-8")
    (lease_dir / f"{prefix}-notapid").write_text("bad", encoding="utf-8")
    assert git.other_active_leases(work, cache) == []

    # Live sibling PID (succeeds or raises PermissionError) is detected;
    # dead PID (ProcessLookupError) is unlinked automatically.
    stale_file = lease_dir / f"{prefix}-424242"
    stale_file.write_text("424242", encoding="utf-8")
    live_file = lease_dir / f"{prefix}-515151"
    live_file.write_text("515151", encoding="utf-8")
    eperm_file = lease_dir / f"{prefix}-616161"
    eperm_file.write_text("616161", encoding="utf-8")

    def fake_kill(pid: int, sig: int) -> None:
        assert sig == 0
        if pid == 424242:
            raise ProcessLookupError("no such process")
        if pid == 616161:
            raise PermissionError("operation not permitted")
        if pid != 515151:
            raise OSError("unexpected")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "kill", fake_kill)
    assert git.other_active_leases(work, cache) == [515151, 616161]
    assert not stale_file.exists()
    assert live_file.exists() and eperm_file.exists()

    # Non-positive PIDs are never alive.
    assert not _ops._pid_alive(0)
    assert not _ops._pid_alive(-1)
    # Generic OSError from os.kill returns False cleanly.
    assert not _ops._pid_alive(999999)

    # Read-only / failing cache mkdir returns None without raising.
    blocking = tmp_path / "blocker"
    blocking.write_text("file-not-dir", encoding="utf-8")
    assert git.acquire_active_lease(work, blocking) is None


def test_windows_liveness_probe_never_calls_os_kill_and_supports_custom_probe(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Kernel32:
        def __init__(self, handle: int, code: int | None) -> None:
            self.handle = handle
            self.code = code
            self.closed: list[int] = []

        def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:
            assert access == 0x1000 and inherit is False and pid == 4242
            return self.handle

        def GetExitCodeProcess(self, handle: int, out: Any) -> int:
            if self.code is None:
                return 0
            out._obj.value = self.code
            return 1

        def CloseHandle(self, handle: int) -> None:
            self.closed.append(handle)

    def probe(dll: _Kernel32, error: int = 0) -> bool:
        return _ops._pid_alive_windows(4242, kernel32=dll, last_error=lambda: error)

    # No handle: ERROR_ACCESS_DENIED means the process exists; anything else is gone.
    assert probe(_Kernel32(0, None), error=5) is True
    assert probe(_Kernel32(0, None), error=87) is False
    # Open handle: STILL_ACTIVE is alive, exited code is dead, query failure is alive.
    for dll, expected in ((_Kernel32(7, 259), True), (_Kernel32(7, 0), False)):
        assert probe(dll) is expected
        assert dll.closed == [7]
    failing = _Kernel32(7, None)
    assert probe(failing) is True
    assert failing.closed == [7]

    if sys.platform == "win32":
        assert _ops._pid_alive_windows(os.getpid()) is True
    else:
        with pytest.raises(AttributeError):
            _ops._pid_alive_windows(os.getpid())
        with pytest.raises(AttributeError):
            _ops._last_error()

    # On win32, _pid_alive dispatches to _pid_alive_windows and never calls os.kill.
    monkeypatch.setattr(sys, "platform", "win32")

    def forbid_kill(pid: int, sig: int) -> None:
        raise AssertionError(f"os.kill({pid}, {sig}) must not be called on Windows")

    monkeypatch.setattr(os, "kill", forbid_kill)
    seen: list[int] = []

    def fake_win_probe(pid: int) -> bool:
        seen.append(pid)
        return pid == 7777

    monkeypatch.setattr(_ops, "_pid_alive_windows", fake_win_probe)
    assert _ops._pid_alive(7777) is True
    assert _ops._pid_alive(8888) is False
    assert seen == [7777, 8888]

    # Custom alive= callback overrides the default OS probe cleanly.
    _, work = repos
    cache = tmp_path / "cache-custom"
    live_lease = git.acquire_active_lease(work, cache, pid=91001)
    dead_lease = git.acquire_active_lease(work, cache, pid=91002)
    assert live_lease is not None and dead_lease is not None
    assert git.other_active_leases(work, cache, alive=lambda pid: pid == 91001) == [
        91001
    ]
    assert live_lease.exists()
    assert not dead_lease.exists()


def test_linked_worktree_shares_active_lease_key_with_main_checkout(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    wt = tmp_path / "linked-wt"
    git.worktree_add(work, wt, "HEAD", detach=True)
    cache = tmp_path / "cache"

    main_lease = git.acquire_active_lease(work, cache, pid=70001)
    wt_lease = git.acquire_active_lease(wt, cache, pid=70002)
    assert main_lease is not None and wt_lease is not None
    # Both share the exact same resolved common-dir hash prefix.
    assert main_lease.name.split("-")[0] == wt_lease.name.split("-")[0]


def test_plugin_hook_acquires_lease_once_per_process_and_registers_atexit(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _registry as registry

    _, work = repos
    cache = tmp_path / "cache"
    data = tmp_path / "data"
    registered: list[tuple[Any, tuple[Any, ...]]] = []

    monkeypatch.delitem(sys.modules, "livery.git._plugin", raising=False)
    monkeypatch.setattr(
        atexit, "register", lambda fn, *args: registered.append((fn, args))
    )
    with registry.capture():
        plugin: Any = importlib.import_module("livery.git._plugin")
    try:
        monkeypatch.setattr(plugin.footman, "data_dir", lambda: data)
        monkeypatch.setattr(plugin.footman, "cache_dir", lambda: cache)
        monkeypatch.setattr(plugin.footman, "prog", lambda: "fm")
        monkeypatch.setattr(plugin.footman, "cwd", lambda: work)
        monkeypatch.setattr(plugin, "config_get", lambda _root, _key: "")
        plugin._READ.clear()
        plugin._LEASE = None
        plugin._LEASE_CHECKED = False

        class _Task:
            def __init__(self) -> None:
                self.env: dict[str, str] = {}
                self.state = type("State", (), {})()

            def mark(self, _name: str, default: Any = None) -> Any:
                return default

        plugin.git_environment(None, _Task())
        plugin.git_environment(None, _Task())
        assert len(registered) == 1
        lease_path = plugin._LEASE
        assert lease_path is not None and lease_path.is_file()

        # Invoking the atexit callback unlinks the lease, and repeating is safe.
        cb, args = registered[0]
        cb(*args)
        assert not lease_path.exists()
        cb(*args)

        # Outside a git checkout, _ensure_lease records no lease and registers nothing.
        non_git = tmp_path / "plain-dir"
        non_git.mkdir()
        monkeypatch.setattr(plugin.footman, "cwd", lambda: non_git)
        plugin._LEASE = None
        plugin._LEASE_CHECKED = False
        plugin.git_environment(None, _Task())
        assert plugin._LEASE is None
        assert len(registered) == 1
    finally:
        sys.modules.pop("livery.git._plugin", None)


# --- quarantine: zero leftover packs, zero blob downloads, clean writes -------


def test_quarantined_remote_snapshot_leaves_zero_new_objects_in_main_and_worktree(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    origin, _work = repos
    other = _clone(tmp_path, "other", origin)
    series = git.Series("unmirrored", window=10, ci_only=False)
    assert (
        series.put(
            _store(other),
            {"row1.json": {"v": "a" * 8192}, "row2.json": {"v": "b" * 8192}},
            message="seed unmirrored",
        )
        == ""
    )

    # Fresh clone over --no-local holds none of the remote store objects.
    desk = tmp_path / "desk"
    _git(tmp_path, "clone", "-q", "--no-local", str(origin), str(desk))
    wt = tmp_path / "desk-wt"
    git.worktree_add(desk, wt, "HEAD", detach=True)

    for checkout in (desk, wt):
        before = _object_files(checkout)
        qdir_seen: Path | None = None
        with git.remote_snapshot(
            _store(checkout), fetch=("unmirrored",), quarantine=True
        ):
            snap = store_module._snapshot(_store(checkout))
            assert snap is not None and snap.quarantine is not None
            qdir_seen = snap.quarantine
            alternates = (snap.quarantine / "info" / "alternates").read_bytes()
            assert alternates.endswith(b"\n") and b"\r" not in alternates
            assert snap.quarantine_gitdir is not None
            head_bytes = (snap.quarantine_gitdir / "HEAD").read_bytes()
            assert head_bytes == b"ref: refs/heads/main\n"
            found = series.rows(_store(checkout))
            assert not found.failed
            assert sorted(r.name for r in found.rows) == ["row1.json", "row2.json"]
        assert qdir_seen is not None and not qdir_seen.exists()
        assert _object_files(checkout) == before


def test_quarantined_snapshot_cleans_up_tempdir_on_exception(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    origin, _ = repos
    desk = tmp_path / "desk"
    _git(tmp_path, "clone", "-q", "--no-local", str(origin), str(desk))
    qdir_seen: Path | None = None
    with (
        pytest.raises(RuntimeError, match="boom"),
        git.remote_snapshot(_store(desk), quarantine=True),
    ):
        snap = store_module._snapshot(_store(desk))
        assert snap is not None and snap.quarantine is not None
        qdir_seen = snap.quarantine
        raise RuntimeError("boom")
    assert qdir_seen is not None and not qdir_seen.exists()


def test_tree_only_series_names_fetches_zero_blobs_and_never_mutates_config(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    origin, _ = repos
    _git(origin, "config", "uploadpack.allowFilter", "true")
    other = _clone(tmp_path, "other", origin)
    series = git.Series("with-blobs", ci_only=False, blobs="reads/")
    assert (
        series.put(
            _store(other),
            {"a.json": {"ok": 1}, "b.json": {"ok": 2}},
            blobs={"reads/deadbeef.json": "HUGE" * 4096},
            message="seed with blobs",
        )
        == ""
    )

    desk = tmp_path / "desk"
    _git(tmp_path, "clone", "-q", "--no-local", str(origin), str(desk))
    cfg_before = (desk / ".git" / "config").read_text(encoding="utf-8")
    objs_before = _object_files(desk)

    with git.remote_snapshot(_store(desk), quarantine=True):
        listed = series.names(_store(desk))
        assert not listed.failed
        assert listed.rows == ()
        assert set(listed.unread) == {"a.json", "b.json", "reads/deadbeef.json"}
        row_count = sum(1 for name in listed.unread if not series.blob(name))
        assert row_count == 2

        # Verify the blob object was NOT fetched into quarantine.
        snap = store_module._snapshot(_store(desk))
        assert (
            snap is not None and snap.quarantine is not None and snap.refs is not None
        )
        commit_sha = snap.refs[series.ref]
        assert commit_sha in snap.trees and commit_sha not in snap.local
        from dulwich.repo import Repo

        with Repo(str(desk), object_directory=str(snap.quarantine)) as qrepo:
            tree = _objects.tree_at(qrepo, commit_sha.encode())
            found_entry = _objects.entry(qrepo, tree, "reads/deadbeef.json")
            assert found_entry is not None
            assert not _objects.holds(qrepo, found_entry[1])

        # A subsequent full rows() read in the same snapshot promotes and reads blobs.
        full = series.rows(_store(desk))
        assert not full.failed
        assert len(full.rows) == 2
        assert full.blobs == {"reads/deadbeef.json": "HUGE" * 4096}
        assert commit_sha in snap.local

    # Zero config mutation (no promisor/partialclonefilter) and zero leftover objects.
    assert (desk / ".git" / "config").read_text(encoding="utf-8") == cfg_before
    assert _object_files(desk) == objs_before

    # Tree-only Series.names() works in non-quarantined snapshots and on absent refs.
    desk2 = tmp_path / "desk2"
    _git(tmp_path, "clone", "-q", "--no-local", str(origin), str(desk2))
    absent = git.Series("never-written", ci_only=False)
    with git.remote_snapshot(_store(desk2)):
        non_q = series.names(_store(desk2))
        assert not non_q.failed
        assert set(non_q.unread) == {"a.json", "b.json", "reads/deadbeef.json"}
        assert absent.names(_store(desk2)) == git.Rows(())


def test_local_and_remote_writes_inside_quarantined_snapshot_stay_consistent(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    origin, _ = repos
    other = _clone(tmp_path, "other", origin)
    remote_series = git.Series("shared", ci_only=False)
    local_series = git.Series("local-only", ci_only=False, local=True)
    assert remote_series.put(_store(other), {"r1": {"v": 1}}, message="r1") == ""

    desk = tmp_path / "desk"
    _git(tmp_path, "clone", "-q", "--no-local", str(origin), str(desk))
    store = _store(desk)

    with git.remote_snapshot(store, fetch=("shared",), quarantine=True):
        # Local non-ci_only write persists into the real repo object store.
        assert local_series.put(store, {"l1": {"v": 10}}, message="l1") == ""
        # merge_refs into a local ref copies quarantined-only blobs to the real repo.
        dst_local = git.LOCAL_NAMESPACE + "merged-local"
        assert (
            git.merge_refs(
                store,
                [
                    git.RefMerge(
                        remote_series.ref,
                        dst_local,
                        "copy to local",
                        lambda ex, inc, _r: (ex | inc, {}),
                    )
                ],
            )
            == ""
        )
        # Remote non-ci_only put merges with quarantined read and pushes cleanly.
        assert remote_series.put(store, {"r2": {"v": 2}}, message="r2") == ""
        # Re-merging after r2 is in the real repo covers the already-held path too.
        assert (
            git.merge_refs(
                store,
                [
                    git.RefMerge(
                        remote_series.ref,
                        dst_local,
                        "copy r2 to local",
                        lambda ex, inc, _r: (ex | inc, {}),
                    )
                ],
            )
            == ""
        )
        # merge_refs into a remote ref inside quarantine also pushes cleanly.
        dst_remote = git.NAMESPACE + "merged-remote"
        assert (
            git.merge_refs(
                store,
                [
                    git.RefMerge(
                        remote_series.ref,
                        dst_remote,
                        "copy to remote",
                        lambda ex, inc, _r: (ex | inc, {}),
                    )
                ],
            )
            == ""
        )

    # After quarantine exits, local refs are fully readable from real .git/objects,
    # and git fsck finds no dangling/missing objects on refs.
    assert [r.name for r in local_series.rows(store).rows] == ["l1"]
    merged_local = git.read(store, git.LOCAL_NAMESPACE + "merged-local")
    assert not merged_local.failed and merged_local.files is not None
    assert set(merged_local.files) == {"r1", "r2"}
    # Remote writes landed on origin cleanly.
    merged_remote = git.read(_store(other), git.NAMESPACE + "merged-remote")
    assert not merged_remote.failed and merged_remote.files is not None
    assert set(merged_remote.files) == {"r1", "r2"}
    fsck = subprocess.run(
        ["git", "fsck", "--no-dangling"], cwd=desk, capture_output=True, text=True
    )
    assert fsck.returncode == 0, fsck.stderr


def test_git_call_supports_stdin_input(repos: tuple[Path, Path]) -> None:
    _, work = repos
    result = git.call(work, "hash-object", "--stdin", input="hello\n")
    assert result.code == 0
    assert len(result.stdout.strip()) == 40
