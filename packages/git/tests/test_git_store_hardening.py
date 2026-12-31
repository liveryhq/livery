"""Hardening tests for StateStore: G8 tree-OID reuse, G4, G5, and G10."""

from __future__ import annotations

import concurrent.futures
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import livery.tools as tools
from git_seeds import clone as _clone
from git_seeds import read_files, repos_fixture  # noqa: F401
from git_seeds import run_git as _git
from git_seeds import store_of as _store
from livery import git
from livery.git import _objects
from livery.git import _store as store_module


def _blob_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Track every Dulwich object lookup by hex OID."""
    from dulwich.repo import Repo

    asked: list[str] = []
    original = Repo.__getitem__

    def _counted(self: Repo, name: bytes) -> Any:
        asked.append(bytes(name).decode("ascii", "replace"))
        return original(self, name)

    monkeypatch.setattr(Repo, "__getitem__", _counted)
    return asked


def test_g8_put_reuses_untouched_tree_oids_without_reading_unchanged_blobs(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-key put on a 50-blob ref never reads or re-hashes untouched blobs."""
    _, work = repos
    store = _store(work)
    local_ref = f"{git.LOCAL_NAMESPACE}fast-put"
    remote_ref = f"{git.NAMESPACE}fast-put"

    seed = {f"item_{i:03d}.json": f'{{"i": {i}}}' for i in range(50)}
    assert git.put(store, local_ref, seed, message="seed local") == ""
    assert git.put(store, remote_ref, seed, message="seed remote") == ""

    with _objects.opened(work) as repo:
        local_sha = _objects.ref_value(repo, local_ref.encode())
        assert local_sha is not None
        entries_before = _objects.tree_mode_entries(repo, local_sha)
    untouched_oids = {
        oid.decode()
        for path, (_mode, oid) in entries_before.items()
        if path != "item_000.json"
    }
    assert len(untouched_oids) == 49

    # 1. Local single-key update (window >= len): zero untouched blob reads!
    asked = _blob_reads(monkeypatch)
    assert (
        git.put(
            store,
            local_ref,
            {"item_000.json": '{"i": 999}'},
            message="update local",
            window=100,
        )
        == ""
    )
    assert not (untouched_oids & set(asked))
    assert git.read(store, local_ref).files == {**seed, "item_000.json": '{"i": 999}'}

    # 2. Remote single-key update inside remote_snapshot: zero untouched blob reads!
    with git.remote_snapshot(store, fetch=("fast-put",)):
        asked.clear()
        assert (
            git.put(
                store,
                remote_ref,
                {"item_000.json": '{"i": 888}'},
                message="update remote",
            )
            == ""
        )
        assert not (untouched_oids & set(asked))
    assert read_files(store, remote_ref) == {**seed, "item_000.json": '{"i": 888}'}

    # 3. Window trim by name (order=None) also skips reading untouched blobs!
    asked.clear()
    assert (
        git.put(
            store,
            local_ref,
            {"item_050.json": '{"i": 50}'},
            message="trim by name",
            window=10,
            order=None,
        )
        == ""
    )
    assert not (untouched_oids & set(asked))
    kept = git.read(store, local_ref).files
    assert kept is not None and len(kept) == 10
    assert "item_050.json" in kept and "item_000.json" not in kept
    monkeypatch.undo()

    # 4. Executable mode preservation & gitlink skipping in tree_mode_entries,
    # plus merge callback reusing unchanged OIDs and window trim with merge.
    probe_exec = work / ".git" / "probe-exec.sh"
    probe_exec.write_text("echo hi\n", encoding="utf-8")
    exec_blob = _git(work, "hash-object", "-w", str(probe_exec)).strip()
    probe_exec.unlink()
    head = git.head_sha(work)
    import subprocess

    custom_tree = subprocess.run(
        ["git", "mktree", "-z"],
        cwd=work,
        input=f"100755 blob {exec_blob}\trun.sh\x00160000 commit {head}\tsub\x00",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    custom_commit = _git(work, "commit-tree", custom_tree, "-m", "exec").strip()
    mode_ref = f"{git.LOCAL_NAMESPACE}mode-keep"
    _git(work, "update-ref", mode_ref, custom_commit)
    assert git.put(store, mode_ref, {"note.json": "{}"}, message="add note") == ""
    with _objects.opened(work) as repo:
        after_sha = _objects.ref_value(repo, mode_ref.encode())
        assert after_sha is not None
        after_entries = _objects.tree_mode_entries(repo, after_sha)
    assert after_entries["run.sh"] == (0o100755, exec_blob.encode())
    assert "sub" not in after_entries

    # Merge callback with window trimming reuses unchanged existing entry OIDs.
    m_ref = f"{git.LOCAL_NAMESPACE}merged-trim"
    assert git.put(store, m_ref, {"a": "1", "b": "2", "c": "3"}, message="seed m") == ""
    assert (
        git.put(
            store,
            m_ref,
            {"c": "33", "d": "4"},
            message="merge trim",
            window=3,
            merge=lambda ex, inc: ex | inc,
        )
        == ""
    )
    assert git.read(store, m_ref).files == {"b": "2", "c": "33", "d": "4"}

    # Quarantined snapshot writing to both a remote ref and a local ref works cleanly.
    other = _clone(work.parent, "other-q", work.parent / "origin.git")
    q_local = f"{git.LOCAL_NAMESPACE}q-local"
    q_rem = f"{git.NAMESPACE}q-rem"
    assert git.put(store, q_local, {"keep": "k"}, message="q1") == ""
    assert git.put(_store(other), q_rem, {"r": "1"}, message="qr") == ""
    with git.remote_snapshot(store, fetch=("q-rem",), quarantine=True):
        assert git.put(store, q_rem, {"r2": "2"}, message="qr2") == ""
        assert git.put(store, q_local, {"added.json": '{"a":2}'}, message="q2") == ""
    assert git.read(store, q_local).files == {
        "keep": "k",
        "added.json": '{"a":2}',
    }
    assert read_files(store, q_rem) == {"r": "1", "r2": "2"}


def test_g8_put_error_branches_corrupt_tree_binary_blob_and_non_repo(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Put refuses cleanly on missing tree, binary blob, or non-repository."""
    _, work = repos
    store = _store(work)

    # 1. Local and remote non-repo, missing tree, and invalid UTF-8 on ordered trim.
    non_repo = tmp_path / "not-a-repo"
    non_repo.mkdir()
    assert "is not a git repository" in git.put(
        _store(non_repo), f"{git.LOCAL_NAMESPACE}x", {"a": "1"}, message="m"
    )

    dangling_local = f"{git.LOCAL_NAMESPACE}dangling"
    (work / ".git" / "refs" / "workshop-local").mkdir(parents=True, exist_ok=True)
    (work / ".git" / "refs" / "workshop-local" / "dangling").write_text(
        "f" * 40 + "\n", encoding="utf-8"
    )
    assert "is not in the repository" in git.put(
        store, dangling_local, {"a": "1"}, message="m"
    )

    with _objects.opened(work) as repo:
        bad_utf8_commit = _objects.root_commit(
            repo,
            {"bad.json": b"\xff", "ok.json": b'{"when":"1"}'},
            "binary",
            identity=store.identity,
            when=datetime.now(UTC),
        )
        bin_local = f"{git.LOCAL_NAMESPACE}bin"
        _objects.point(repo, bin_local.encode(), bad_utf8_commit)
    assert "the tree's files:" in git.put(
        store,
        bin_local,
        {"new.json": '{"when":"2"}'},
        message="trim",
        window=2,
        order=store_module._by_when,
    )

    # Remote missing tree, binary blob, commit write OSError, and non-repo.
    rem_ref = f"{git.NAMESPACE}bad-rem"
    monkeypatch.setattr(
        store_module, "_resolve_sha", lambda *_a, **_kw: ("e" * 40, False, "")
    )
    assert "is not in the repository" in git.put(
        store, rem_ref, {"a": "1"}, message="m"
    )
    monkeypatch.setattr(
        store_module,
        "_resolve_sha",
        lambda *_a, **_kw: (bad_utf8_commit.decode(), False, ""),
    )
    assert "the tree's files:" in git.put(
        store,
        rem_ref,
        {"new.json": '{"when":"2"}'},
        message="m",
        window=2,
        order=store_module._by_when,
    )
    assert "is not a git repository" in git.put(
        _store(non_repo), rem_ref, {"a": "1"}, message="m"
    )
    monkeypatch.setattr(
        store_module, "_resolve_sha", lambda *_a, **_kw: (None, False, "")
    )
    monkeypatch.setattr(
        _objects,
        "root_commit",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert "the commit could not be written: disk full" in git.put(
        store, rem_ref, {"a": "1"}, message="m"
    )
    monkeypatch.undo()

    # Exercise successful _build_commit, monkeypatched local/remote read hook,
    # and _fetch_head / _resolve_sha empty-FETCH_HEAD retry + failure branches.
    built_sha, built_why = store_module._build_commit(store, {"ok": "{}"}, "direct")
    assert len(built_sha) == 40 and built_why == ""

    real_read = store_module.read
    monkeypatch.setattr(store_module, "read", lambda s, r: real_read(s, r))
    assert (
        git.put(store, f"{git.LOCAL_NAMESPACE}via-read-hook", {"x": "1"}, message="h")
        == ""
    )
    monkeypatch.setattr(
        store_module,
        "read",
        lambda _s, _r: git.Read(None, None, failed=True, reason="hook boom"),
    )
    assert "hook boom" in git.put(
        store, f"{git.LOCAL_NAMESPACE}via-read-hook", {"x": "2"}, message="h"
    )
    monkeypatch.undo()

    fetch_head_file = work / ".git" / "FETCH_HEAD"
    # 1) Empty FETCH_HEAD populated on retry sleep -> succeeds.
    fetch_head_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        time,
        "sleep",
        lambda _s: fetch_head_file.write_text(
            f"{built_sha}\t\tref\n", encoding="utf-8"
        ),
    )
    assert store_module._fetch_head(store) == built_sha

    # 2) Permanently empty FETCH_HEAD after git fetch -> _resolve_sha reports failure.
    fetch_head_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        store_module,
        "_git",
        lambda *_a, **_kw: tools.Result(0, stdout="", stderr=""),
    )
    assert store_module._resolve_sha(store, rem_ref) == (
        None,
        True,
        "FETCH_HEAD was empty after fetch",
    )


def test_g4_vanished_remote_ref_relists_once_and_fetches_survivors(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a listed remote ref vanishes before fetch, _bring relists and succeeds."""
    origin, _work = repos
    other = _clone(tmp_path, "other-vanish", origin)
    fresh = _clone(tmp_path, "fresh-vanish", origin)
    family = git.Keyed("run", ("run", "leg"), ci_only=False)
    leg_a = family.series("42", "ubuntu")
    leg_b = family.series("42", "macos")

    assert leg_a.put(_store(other), {"r": {"ok": 1}}, message="a") == ""
    assert leg_b.put(_store(other), {"r": {"ok": 2}}, message="b") == ""

    real_git = store_module._git
    deleted_once = {"done": False}

    def _delete_leg_a_before_fetch(root: Path, *args: str) -> tools.Result:
        if (
            root == fresh
            and args
            and args[0] == "fetch"
            and not deleted_once["done"]
            and leg_a.ref in args
        ):
            deleted_once["done"] = True
            assert git.drop(_store(other), leg_a.ref) == ""
        return real_git(root, *args)

    monkeypatch.setattr(store_module, "_git", _delete_leg_a_before_fetch)

    with git.remote_snapshot(_store(fresh), fetch=("run/42/",)):
        assert deleted_once["done"]
        # Vanished leg_a reads as clean absence; surviving leg_b reads cleanly!
        rows_a = leg_a.rows(_store(fresh))
        rows_b = leg_b.rows(_store(fresh))
        assert not rows_a.failed and rows_a.rows == ()
        assert not rows_b.failed and [r.data["ok"] for r in rows_b.rows] == [2]
    monkeypatch.undo()

    # Also test when ALL requested refs vanish before fetch, and when relisting fails!
    only_ref = f"{git.NAMESPACE}ephemeral"
    assert git.put(_store(other), only_ref, {"x": "1"}, message="eph") == ""
    snap_all_gone = store_module._Snapshot({only_ref: "a" * 40})
    assert git.drop(_store(other), only_ref) == ""
    assert store_module._bring(_store(fresh), snap_all_gone, {only_ref: "a" * 40}) == {}

    snap_relist_fail = store_module._Snapshot({only_ref: "b" * 40})
    monkeypatch.setattr(
        store_module, "_list_namespace", lambda _s: (None, "network down")
    )
    failed = store_module._bring(_store(fresh), snap_relist_fail, {only_ref: "b" * 40})
    assert failed == {only_ref: "the remote could not be listed: network down"}


def test_g5_multithreaded_concurrent_puts_use_unique_scratch_refs_and_clean_up(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    """Concurrent threads across worktrees write without scratch-ref lock collisions."""
    origin, work = repos
    wt2 = tmp_path / "wt2"
    _git(work, "worktree", "add", "-q", "-b", "wt-two", str(wt2))

    # 1. Multi-thread local CAS contention onto the same local ref succeeds!
    shared_local = f"{git.LOCAL_NAMESPACE}contended"

    def _write_local(idx: int) -> str:
        target_root = work if idx % 2 == 0 else wt2
        return git.put(
            _store(target_root),
            shared_local,
            {f"k{idx:02d}.json": json.dumps({"idx": idx})},
            message=f"local {idx}",
            attempts=20,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_write_local, range(12)))
    assert outcomes == [""] * 12
    merged_local = git.read(_store(work), shared_local).files
    assert merged_local is not None and len(merged_local) == 12

    # 2. Multi-thread remote CAS contention across clones -> all writers succeed!
    clones = [_clone(tmp_path, f"writer-{i}", origin) for i in range(4)]
    shared_remote = f"{git.NAMESPACE}contended-remote"

    def _write_remote(idx: int) -> str:
        return git.put(
            _store(clones[idx % len(clones)]),
            shared_remote,
            {f"r{idx:02d}.json": str(idx)},
            message=f"remote {idx}",
            attempts=16,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        rem_outcomes = list(pool.map(_write_remote, range(8)))
    assert rem_outcomes == [""] * 8
    remote_files = read_files(_store(work), shared_remote)
    assert remote_files is not None and len(remote_files) == 8

    # Zero temporary refs/workshop-import/* refs remain in work or clones!
    assert git.list_refs(_store(work), store_module.IMPORT_PREFIX) == {}
    for clone_dir in clones:
        assert git.list_refs(_store(clone_dir), store_module.IMPORT_PREFIX) == {}


def test_g5_local_cas_retry_paths_and_g10_drop_guards(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover local CAS contention backoff and offline/ci_only guards on drop."""
    _, work = repos
    local_desk = _store(work, in_ci=False)
    ci_runner = _store(work, in_ci=True)
    remote_ref = f"{git.NAMESPACE}guarded"
    remote_ref_2 = f"{git.NAMESPACE}guarded-2"
    local_ref = f"{git.LOCAL_NAMESPACE}guarded-local"

    assert (
        git.put(ci_runner, remote_ref, {"a": "1"}, message="seed 1", ci_only=True) == ""
    )
    assert (
        git.put(ci_runner, remote_ref_2, {"b": "2"}, message="seed 2", ci_only=True)
        == ""
    )
    assert git.put(local_desk, local_ref, {"l": "1"}, message="seed l") == ""

    # G10: ci_only refuses drop/drop_many outside CI and succeeds inside CI.
    assert "only a CI run writes this series" in git.drop(
        local_desk, remote_ref, ci_only=True
    )
    many_ci_refused = git.drop_many(
        local_desk, [remote_ref, remote_ref_2, "refs/heads/main"], ci_only=True
    )
    assert "only a CI run writes this series" in many_ci_refused[remote_ref]
    assert "only a CI run writes this series" in many_ci_refused[remote_ref_2]
    assert many_ci_refused["refs/heads/main"].startswith("refusing refs/heads/main")

    # G10: offline fetched_snapshot refuses remote drop/drop_many, allows local drop!
    assert git.fetch_store(local_desk, series=("guarded", "guarded-2")).why == ""
    with git.fetched_snapshot(local_desk):
        assert "writes nothing to origin" in git.drop(local_desk, remote_ref)
        many_offline = git.drop_many(local_desk, [remote_ref, remote_ref_2, local_ref])
        assert "writes nothing to origin" in many_offline[remote_ref]
        assert "writes nothing to origin" in many_offline[remote_ref_2]
        assert many_offline[local_ref] == ""
    assert git.read(local_desk, local_ref).sha is None
    # Remote refs were untouched while offline; CI runner can now drop them.
    assert read_files(ci_runner, remote_ref) == {"a": "1"}
    assert git.drop(ci_runner, remote_ref, ci_only=True) == ""
    assert git.drop_many(ci_runner, [remote_ref_2], ci_only=True) == {remote_ref_2: ""}

    # Local CAS retry exhaustion & quarantined local CAS retry + OSError coverage.
    sleeps: list[float] = []
    monkeypatch.setattr(store_module, "_cas_backoff", lambda a: sleeps.append(float(a)))
    monkeypatch.setattr(_objects, "set_ref", lambda *_a, **_kw: False)
    assert "gave up on" in git.put(
        local_desk, local_ref, {"x": "1"}, message="cas", attempts=2
    )
    assert sleeps == [0.0]

    with git.remote_snapshot(local_desk, quarantine=True):
        assert "gave up on" in git.put(
            local_desk, local_ref, {"x": "1"}, message="q-cas", attempts=2
        )
        monkeypatch.setattr(
            _objects,
            "set_ref",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("q-locked")),
        )
        assert "update refused: q-locked" in git.put(
            local_desk, local_ref, {"x": "1"}, message="q-err"
        )

    # Exercise monkeypatched store_module.read local CAS retry, OSError, and failure.
    monkeypatch.setattr(
        store_module,
        "read",
        lambda _s, _r: git.Read(None, None, failed=True, reason="custom fail"),
    )
    assert "custom fail" in git.put(local_desk, local_ref, {"x": "1"}, message="rf")
    monkeypatch.setattr(
        store_module,
        "read",
        lambda _s, _r: git.Read({}, None, failed=False),
    )
    assert "update refused: q-locked" in git.put(
        local_desk, local_ref, {"x": "1"}, message="ro", window=1
    )
    monkeypatch.setattr(_objects, "set_ref", lambda *_a, **_kw: False)
    assert "gave up on" in git.put(
        local_desk, local_ref, {"x": "1"}, message="rc", attempts=2
    )
    monkeypatch.setattr(
        _objects,
        "root_commit",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no disk")),
    )
    assert "the commit could not be written: no disk" in git.put(
        local_desk, local_ref, {"x": "1"}, message="rd"
    )


def test_waiting_ref_dir_rmdir_race_and_loose_object_lock_contention(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _waiting ENOENT/EINVAL retry/timeout and add_object lock races."""
    import errno

    from dulwich.file import FileLocked
    from dulwich.objects import ShaFile

    _, work = repos
    monkeypatch.setattr(_objects, "LOCK_PAUSE", 0.002)
    monkeypatch.setattr(_objects, "LOCK_WAIT", 0.1)

    # 1. _waiting retries transient FileNotFoundError (Linux ENOENT), EINVAL
    #    (macOS APFS concurrent os.rmdir), and Windows WinError 5 / 32
    #    (STATUS_DELETE_PENDING / sharing violation on loose ref replace).
    class _WinPermissionError(PermissionError):
        def __init__(self, winerror: int, message: str) -> None:
            super().__init__(errno.EACCES, message)
            self.winerror = winerror

    race_calls = 0

    def _transient_rmdir_race() -> str:
        nonlocal race_calls
        race_calls += 1
        if race_calls == 1:
            raise FileNotFoundError("refs/workshop-import vanished mid-open")
        if race_calls == 2:
            raise OSError(errno.EINVAL, "Invalid argument")
        if race_calls == 3:
            raise _WinPermissionError(5, "Access is denied")
        if race_calls == 4:
            raise _WinPermissionError(32, "Sharing violation")
        return "ok"

    assert _objects._waiting(_transient_rmdir_race) == "ok"
    assert race_calls == 5

    # 2. _waiting re-raises FileNotFoundError once LOCK_WAIT is exhausted, and
    #    re-raises unrelated OSErrors immediately without waiting.
    def _permanent_fnf() -> str:
        raise FileNotFoundError("genuinely missing path")

    with pytest.raises(FileNotFoundError, match="genuinely missing path"):
        _objects._waiting(_permanent_fnf)

    non_retryable_calls = 0

    def _unrelated_oserror() -> str:
        nonlocal non_retryable_calls
        non_retryable_calls += 1
        raise PermissionError(errno.EACCES, "permission denied")

    with pytest.raises(PermissionError, match="permission denied"):
        _objects._waiting(_unrelated_oserror)
    assert non_retryable_calls == 1

    # 3. root_commit_from_entries retries FileLocked on store.add_object, ignores
    #    FileExistsError/PermissionError when a sibling writer already stored obj.id,
    #    and re-raises PermissionError when obj.id is still absent from store.
    with _objects.opened(work) as repo:
        real_add = repo.object_store.add_object
        state = {"locked_once": False, "raced_exists": False}

        def _contended_add(obj: ShaFile) -> None:
            if not state["locked_once"]:
                state["locked_once"] = True
                raise FileLocked(b"obj", b"obj.lock")
            if not state["raced_exists"]:
                state["raced_exists"] = True
                real_add(obj)
                raise FileExistsError("already linked 0o444")
            real_add(obj)

        monkeypatch.setattr(repo.object_store, "add_object", _contended_add)
        commit_sha = _objects.root_commit_from_entries(
            repo,
            {},
            {"raced.json": b'{"ok":true}'},
            "raced write",
            identity=("tester", "tester@example.invalid"),
            when=datetime.now(UTC),
        )
        assert len(commit_sha) == 40
        assert state == {"locked_once": True, "raced_exists": True}

        # Genuine PermissionError (object never landed in store) still propagates.
        def _denied_add(_obj: ShaFile) -> None:
            raise PermissionError("read-only object store")

        monkeypatch.setattr(repo.object_store, "add_object", _denied_add)
        with pytest.raises(PermissionError, match="read-only object store"):
            _objects.root_commit_from_entries(
                repo,
                {},
                {"never-written-unique.json": b'{"never":1}'},
                "denied write",
                identity=("tester", "tester@example.invalid"),
                when=datetime.now(UTC),
            )
