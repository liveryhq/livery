"""The state store: batching, process budgets, and multi-ref merges."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from git_seeds import (
    IDENTITY,
    read_files,
    repos_fixture,  # noqa: F401
)
from git_seeds import (
    clone as _clone,
)
from git_seeds import (
    run_git as _git,
)
from git_seeds import (
    store_of as _store,
)
from livery import git
from livery.git import _objects
from livery.git import _store as store_module
from livery.git.testing import counting_spawns

REF = git.NAMESPACE + "metrics"


ROWS = git.Series("rows", window=3, ci_only=False, schema=2)


def _object_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every object the store reads in-process from here on, by its id."""
    from dulwich.repo import Repo

    asked: list[str] = []
    original = Repo.__getitem__

    def counted(self: Repo, name: bytes) -> Any:
        asked.append(bytes(name).decode())
        return original(self, name)

    monkeypatch.setattr(Repo, "__getitem__", counted)
    return asked


def test_a_write_whose_commit_cannot_be_written_is_refused_naming_why(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, work = repos

    def no_space(*_: Any, **__: Any) -> bytes:
        raise OSError("no space")

    monkeypatch.setattr(_objects, "root_commit", no_space)
    why = ROWS.put(_store(work), {"a": {"x": 1}, "b": {"x": 2}}, message="two")
    assert why == "the commit could not be written: no space"
    monkeypatch.undo()
    assert ROWS.rows(_store(work)) == git.Rows(())


def test_a_written_row_carries_no_platform_line_ends(
    repos: tuple[Path, Path],
) -> None:
    # The import stream goes as bytes: the blob git holds is the row's
    # UTF-8 exactly, whatever platform wrote it, so a reader on another
    # platform finds the same bytes and the same blob id.
    _, work = repos
    assert (
        ROWS.put(_store(work), {"a": {"x": "caf\u00e9", "n": [1, 2]}}, message="one")
        == ""
    )
    found = git.read(_store(work), ROWS.ref)
    assert found.files is not None and found.sha is not None
    blob = subprocess.run(
        ["git", "show", f"{found.sha}:a"], cwd=work, capture_output=True, check=True
    ).stdout
    assert blob == found.files["a"].encode("utf-8")
    assert b"\r" not in blob


def test_a_read_and_a_write_cost_a_fixed_handful_of_processes(
    repos: tuple[Path, Path],
) -> None:
    # The pin: a series of sixty rows costs the same processes as one
    # of six. A write is a read (the fetch), the commit written
    # in-process, and the push.
    _, work = repos
    wide = git.Series("wide", window=400, ci_only=False, schema=2)
    assert wide.put(_store(work), {"r000": {"x": 0}}, message="one") == ""
    with counting_spawns() as six:
        assert (
            wide.put(
                _store(work),
                {f"r{n:03d}": {"x": n} for n in range(1, 7)},
                message="six",
            )
            == ""
        )
    with counting_spawns() as sixty:
        assert (
            wide.put(
                _store(work),
                {f"r{n:03d}": {"x": n} for n in range(7, 67)},
                message="sixty",
            )
            == ""
        )
    # The fetch and the push: two, whatever the size, and no readback.
    assert six["git"] == sixty["git"] == 2, (six, sixty)
    assert sixty["git ls-remote"] == 0
    with counting_spawns() as reading:
        found = wide.rows(_store(work))
    assert len(found.rows) == 67 and not found.failed
    assert reading["git"] == 1, reading


def test_put_merge_combines_concurrent_writes_to_the_same_file(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:

    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    series = git.Series("merged", ci_only=False)
    assert (
        series.put(_store(work), {"u.json": {"counts": {"green": 1}}}, message="a")
        == ""
    )

    def merge_counts(
        existing: dict[str, str], incoming: dict[str, str]
    ) -> dict[str, str]:
        out = dict(existing)
        for name, raw in incoming.items():
            if name not in out:
                out[name] = raw
                continue
            left = json.loads(out[name])
            right = json.loads(raw)
            counts = dict(left.get("counts", {}))
            for key, value in right.get("counts", {}).items():
                counts[key] = counts.get(key, 0) + value
            out[name] = json.dumps({**right, "counts": counts}, sort_keys=True)
        return out

    assert (
        series.put(
            _store(other),
            {"u.json": {"counts": {"red": 2}}},
            message="b",
            merge=merge_counts,
        )
        == ""
    )
    row, why = series.row(_store(work), "u.json")
    assert why == "" and row is not None
    assert row.data["counts"] == {"green": 1, "red": 2}


def test_drop_many_batches_and_falls_back_on_error(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    store = _store(work)
    remote_refs = [f"{git.NAMESPACE}plan/drop-{i}" for i in range(3)]
    for ref in remote_refs:
        assert git.put(store, ref, {"a.json": "{}"}, message="seed") == ""
    local_ref = f"{git.LOCAL_NAMESPACE}drop-local"
    assert git.put(store, local_ref, {"a.json": "{}"}, message="seed local") == ""

    # Single remote ref, local ref, and outside-namespace refusal.
    mixed = git.drop_many(store, ["refs/heads/main", local_ref, remote_refs[0]])
    assert mixed["refs/heads/main"].startswith("refusing refs/heads/main")
    assert mixed[local_ref] == ""
    assert mixed[remote_refs[0]] == ""

    # Remaining two remote refs drop in one batch push.
    batched = git.drop_many(store, remote_refs[1:])
    assert batched == {remote_refs[1]: "", remote_refs[2]: ""}
    assert git.list_refs(store, f"{git.NAMESPACE}plan/") == {}

    # Batch fallback when origin is unreachable returns per-ref failure reasons.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    failed = git.drop_many(store, [f"{git.NAMESPACE}plan/a", f"{git.NAMESPACE}plan/b"])
    assert all("delete refused" in why for why in failed.values())


def test_merge_refs_reuses_unchanged_blobs_in_one_push_and_handles_errors(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, work = repos
    other = _clone(tmp_path, "other", origin)
    store = _store(work)
    other_store = _store(other)

    # Empty ops is a no-op.
    assert git.merge_refs(store, []) == ""

    src1 = f"{git.NAMESPACE}proved/branch/leg1"
    dst1 = f"{git.NAMESPACE}proved/main/leg1"
    src2 = f"{git.NAMESPACE}proved/branch/leg2"
    dst2 = f"{git.NAMESPACE}proved/main/leg2"
    missing_src = f"{git.NAMESPACE}proved/branch/missing"

    # Seed main and branch with shared unchanged blobs + one colliding file.
    assert (
        git.put(
            store,
            dst1,
            {"blobs/big": "untouched-main", "shared.json": "v1", "only_main.json": "m"},
            message="seed main 1",
        )
        == ""
    )
    assert (
        git.put(
            store,
            src1,
            {
                "blobs/new": "untouched-branch",
                "shared.json": "v2",
                "only_branch.json": "b",
            },
            message="seed branch 1",
        )
        == ""
    )
    assert (
        git.put(
            store,
            src2,
            {"blobs/two": "branch-two", "row.json": "r2"},
            message="seed branch 2",
        )
        == ""
    )

    # Refusals: bad target namespace, ci_only, offline snapshot.
    def noop_merge(
        ex: dict[str, bytes], inc: dict[str, bytes], _read: Any
    ) -> tuple[dict[str, bytes], dict[str, str]]:
        return ex | inc, {}

    assert git.merge_refs(
        store, [git.RefMerge(src1, "refs/heads/main", "bad", noop_merge)]
    ).startswith("refusing refs/heads/main")
    assert "only a CI run" in git.merge_refs(
        store, [git.RefMerge(src1, dst1, "ci", noop_merge)], ci_only=True
    )
    assert git.fetch_store(store, series=("metrics",)).why == ""
    # Local target inside offline fetched_snapshot is allowed.
    lsrc_off = f"{git.LOCAL_NAMESPACE}off-src"
    ldst_off = f"{git.LOCAL_NAMESPACE}off-dst"
    assert git.put(store, lsrc_off, {"ok.json": "1"}, message="off-local") == ""
    with git.fetched_snapshot(store):
        assert "writes nothing to origin" in git.merge_refs(
            store, [git.RefMerge(src1, dst1, "off", noop_merge)]
        )
        assert (
            git.merge_refs(
                store, [git.RefMerge(lsrc_off, ldst_off, "off-ok", noop_merge)]
            )
            == ""
        )

    def combine(
        existing: dict[str, bytes],
        incoming: dict[str, bytes],
        read_text: Any,
    ) -> tuple[dict[str, bytes], dict[str, str]]:
        kept = dict(existing)
        new_texts: dict[str, str] = {}
        for name, in_oid in incoming.items():
            ex_oid = kept.get(name)
            if ex_oid is None or ex_oid == in_oid:
                kept[name] = in_oid
            else:
                new_texts[name] = f"{read_text(ex_oid)}+{read_text(in_oid)}"
        return kept, new_texts

    # Track object reads and git spawns across a 2-ref batch merge inside one snapshot.
    with git.remote_snapshot(store, fetch=("proved/",)):
        # Capture unchanged blob ids before merging.
        with _objects.opened(work) as repo:
            dst1_sha = git.read(store, dst1).sha
            src1_sha = git.read(store, src1).sha
            assert dst1_sha and src1_sha
            dst1_entries = _objects.tree_entries(repo, dst1_sha.encode())
            src1_entries = _objects.tree_entries(repo, src1_sha.encode())
            # Also exercise read_blob on a non-blob (commit OID).
            with pytest.raises(_objects.Unresolved, match="is not a blob"):
                _objects.read_blob(repo, dst1_sha.encode())

        asked = _object_reads(monkeypatch)
        with counting_spawns() as spawns:
            why = git.merge_refs(
                store,
                [
                    git.RefMerge(src1, dst1, "merge 1", combine),
                    git.RefMerge(src2, dst2, "merge 2", combine),
                    git.RefMerge(
                        missing_src, f"{git.NAMESPACE}proved/main/m", "miss", combine
                    ),
                ],
            )
        assert why == ""
        # Both remote refs moved in a single git push.
        pushes = [cmd for cmd in spawns if "push" in cmd]
        assert len(pushes) == 1
        # Unchanged blobs were never read/decompressed.
        assert dst1_entries["blobs/big"].decode() not in asked
        assert src1_entries["blobs/new"].decode() not in asked

        # Re-merging identical trees is a no-op (zero pushes).
        with counting_spawns() as spawns2:
            assert (
                git.merge_refs(store, [git.RefMerge(src2, dst2, "noop 2", noop_merge)])
                == ""
            )
        assert [cmd for cmd in spawns2 if "push" in cmd] == []

    assert read_files(store, dst1) == {
        "blobs/big": "untouched-main",
        "blobs/new": "untouched-branch",
        "only_main.json": "m",
        "only_branch.json": "b",
        "shared.json": "v1+v2",
    }
    assert read_files(store, dst2) == {"blobs/two": "branch-two", "row.json": "r2"}

    # Missing source alone returns "" cleanly.
    assert (
        git.merge_refs(store, [git.RefMerge(missing_src, dst1, "absent", noop_merge)])
        == ""
    )

    # Local ref merge + local CAS retry + local OSError.
    lsrc = f"{git.LOCAL_NAMESPACE}merge-src"
    ldst = f"{git.LOCAL_NAMESPACE}merge-dst"
    assert git.put(store, lsrc, {"a.json": "1"}, message="lsrc") == ""
    real_set = _objects.set_ref
    flaked = {"once": False}

    def flaky_set(repo: Any, ref: bytes, new: bytes, old: bytes | None) -> bool:
        if not flaked["once"]:
            flaked["once"] = True
            return False
        return real_set(repo, ref, new, old)

    monkeypatch.setattr(_objects, "set_ref", flaky_set)
    assert git.merge_refs(store, [git.RefMerge(lsrc, ldst, "local", noop_merge)]) == ""
    assert read_files(store, ldst) == {"a.json": "1"}

    # Local OSError on set_ref.
    assert git.put(store, lsrc, {"b.json": "2"}, message="lsrc2") == ""
    monkeypatch.setattr(
        _objects, "set_ref", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("lock"))
    )
    assert "update refused: lock" in git.merge_refs(
        store, [git.RefMerge(lsrc, ldst, "local-err", noop_merge)]
    )
    monkeypatch.setattr(_objects, "set_ref", real_set)

    # Stale lease retry on remote batch push, and gave-up when attempts exhausted.
    assert git.put(store, src2, {"extra.json": "x"}, message="src2 extra") == ""
    real_push = store_module._git
    raced = {"done": False}

    def race_once(root: Path, *args: str) -> Any:
        if "push" in args and not raced["done"]:
            raced["done"] = True
            assert (
                git.put(other_store, dst2, {"concurrent.json": "c"}, message="race")
                == ""
            )
        return real_push(root, *args)

    monkeypatch.setattr(store_module, "_git", race_once)
    with git.remote_snapshot(store, fetch=("proved/",)):
        assert (
            git.merge_refs(store, [git.RefMerge(src2, dst2, "raced", noop_merge)]) == ""
        )
    after_race = read_files(store, dst2)
    assert after_race is not None
    assert "concurrent.json" in after_race
    assert "extra.json" in after_race

    # Exhausted attempts when push keeps returning stale.
    from types import SimpleNamespace

    assert git.put(store, src2, {"extra2.json": "x2"}, message="src2 extra2") == ""
    stale_fake = SimpleNamespace(code=1, stdout="", stderr="! [rejected] stale info")
    monkeypatch.setattr(
        store_module,
        "_git",
        lambda root, *args: stale_fake if "push" in args else real_push(root, *args),
    )
    assert "gave up" in git.merge_refs(
        store, [git.RefMerge(src2, dst2, "stale", noop_merge)], attempts=1
    )

    # Non-stale push refusal.
    bad_fake = SimpleNamespace(code=1, stdout="", stderr="fatal: remote error")
    monkeypatch.setattr(
        store_module,
        "_git",
        lambda root, *args: bad_fake if "push" in args else real_push(root, *args),
    )
    assert "push refused: fatal: remote error" in git.merge_refs(
        store, [git.RefMerge(src2, dst2, "err", noop_merge)], attempts=1
    )
    monkeypatch.setattr(store_module, "_git", real_push)

    # Empty source tree is skipped cleanly.
    monkeypatch.setattr(_objects, "tree_entries", lambda _repo, _sha: {})
    assert git.merge_refs(store, [git.RefMerge(src2, dst2, "empty", noop_merge)]) == ""
    # Commit write failure (OSError inside repo open).
    monkeypatch.setattr(
        _objects,
        "tree_entries",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert "the commit could not be written: disk full" in git.merge_refs(
        store, [git.RefMerge(src2, dst2, "disk", noop_merge)]
    )
    monkeypatch.undo()

    # Unreadable source and unreadable target fail open cleanly.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    assert "could not read" in git.merge_refs(
        store, [git.RefMerge(src1, dst1, "badsrc", noop_merge)]
    )
    assert "refusing to write" in git.merge_refs(
        store, [git.RefMerge(lsrc, dst1, "baddst", noop_merge)]
    )


def test_root_commit_serializes_each_directory_tree_once(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested trees are linked bottom-up so large subdirs stay O(N), not O(N^2)."""
    from datetime import UTC, datetime

    from dulwich.objects import Tree

    _, work = repos
    calls = 0
    real_serialize = Tree._serialize

    def counted_serialize(self: Tree) -> list[bytes]:
        nonlocal calls
        calls += 1
        return real_serialize(self)

    monkeypatch.setattr(Tree, "_serialize", counted_serialize)
    files = {f"reads/f{i:03d}.json": b"x" for i in range(100)}
    files["a/b/c.json"] = b"nested"
    with _objects.opened(work) as repo:
        sha = _objects.root_commit(
            repo, files, "linear", identity=IDENTITY, when=datetime.now(UTC)
        )
        entries = _objects.tree_entries(repo, sha)
    assert len(entries) == 101
    assert "a/b/c.json" in entries
    # 4 unique trees: "", "reads", "a", "a/b" (serialized at most twice each).
    assert calls <= 8


def test_put_many_batches_remote_and_local_refs(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    """put_many writes multiple refs in a single remote push and handles local refs."""
    _, work = repos
    store = _store(work)
    assert git.put_many(store, []) == ""

    r1 = f"{git.TRACE_NAMESPACE}run/10/leg-a"
    r2 = f"{git.TRACE_NAMESPACE}run/10/leg-b"
    local_ref = f"{git.LOCAL_NAMESPACE}batch-local"
    ops = [
        git.RefPut(r1, {"trace.json": '{"a":1}', "job.json": '{"job":"a"}'}, "trace a"),
        git.RefPut(r2, {"trace.json": '{"b":2}', "job.json": '{"job":"b"}'}, "trace b"),
        git.RefPut(local_ref, {"x.json": '{"x":3}'}, "local"),
    ]
    with counting_spawns() as spawns:
        assert git.put_many(store, ops) == ""
    # Outside a snapshot: 1 ls-remote + 1 batched push.
    assert spawns["git push"] == 1
    assert spawns["git ls-remote"] == 1
    assert read_files(store, r1) == {"trace.json": '{"a":1}', "job.json": '{"job":"a"}'}
    assert read_files(store, r2) == {"trace.json": '{"b":2}', "job.json": '{"job":"b"}'}
    local_read = git.read(store, local_ref)
    assert local_read.files == {"x.json": '{"x":3}'}

    # Inside a remote_snapshot: 0 ls-remote + 1 batched push, and overwrites existing.
    with git.remote_snapshot(store), counting_spawns() as snap_spawns:
        assert (
            git.put_many(
                store,
                [
                    git.RefPut(r1, {"trace.json": '{"a":2}'}, "update a"),
                    git.RefPut(r2, {"trace.json": '{"b":3}'}, "update b"),
                ],
            )
            == ""
        )
    assert snap_spawns["git push"] == 1
    assert snap_spawns["git ls-remote"] == 0
    assert read_files(store, r1) == {"trace.json": '{"a":2}'}
    assert read_files(store, r2) == {"trace.json": '{"b":3}'}

    # Concurrent update on another clone triggers CAS retry and succeeds.
    other = _clone(tmp_path, "other-put-many", tmp_path / "origin.git")
    with git.remote_snapshot(store):
        assert (
            git.put(_store(other), r1, {"trace.json": '{"a":99}'}, message="race") == ""
        )
        assert (
            git.put_many(
                store,
                [git.RefPut(r1, {"trace.json": '{"a":100}'}, "winner")],
            )
            == ""
        )
    assert read_files(store, r1) == {"trace.json": '{"a":100}'}


def test_put_many_refusals_and_failures(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """put_many enforces namespace, ci_only, offline snapshot, and error paths."""
    _, work = repos
    store = _store(work)
    r1 = f"{git.TRACE_NAMESPACE}run/11/leg-a"
    local_ref = f"{git.LOCAL_NAMESPACE}put-many-err"

    assert "refusing refs/heads/main" in git.put_many(
        store, [git.RefPut("refs/heads/main", {"a": "1"}, "bad")]
    )
    local_only = _store(work, in_ci=False)
    assert "only a CI run" in git.put_many(
        local_only, [git.RefPut(r1, {"a": "1"}, "ci")], ci_only=True
    )
    # Offline snapshot refuses remote writes and allows local writes.
    assert git.fetch_store(store, series=(ROWS.name,))[:2] == (0, "")
    with git.fetched_snapshot(store):
        assert "writes nothing to origin" in git.put_many(
            store, [git.RefPut(r1, {"a": "1"}, "offline")]
        )
        assert (
            git.put_many(store, [git.RefPut(local_ref, {"a": "1"}, "local-offline")])
            == ""
        )

    # Updating an existing remote ref outside a snapshot + stale retry outside snapshot.
    assert git.put_many(store, [git.RefPut(r1, {"a": "1"}, "seed")]) == ""
    assert git.put_many(store, [git.RefPut(r1, {"a": "2"}, "overwrite")]) == ""
    stale_calls = 0
    base_git = store_module._git

    def stale_once(root: Path, *args: str) -> Any:
        nonlocal stale_calls
        if args and args[0] == "push" and stale_calls == 0:
            stale_calls += 1
            return type("R", (), {"code": 1, "stdout": "", "stderr": "stale info"})()
        return base_git(root, *args)

    monkeypatch.setattr(store_module, "_git", stale_once)
    assert git.put_many(store, [git.RefPut(r1, {"a": "3"}, "retry-no-snap")]) == ""
    monkeypatch.undo()

    # Commit write OSError.
    monkeypatch.setattr(
        _objects,
        "root_commit_from_entries",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no space")),
    )
    assert "the commit could not be written: no space" in git.put_many(
        store, [git.RefPut(r1, {"a": "1"}, "disk")]
    )
    monkeypatch.undo()

    # Local ref CAS exhaustion and OSError.
    monkeypatch.setattr(_objects, "set_ref", lambda *_a, **_kw: False)
    assert "gave up on" in git.put_many(
        store, [git.RefPut(local_ref, {"a": "1"}, "cas")], attempts=1
    )
    monkeypatch.setattr(
        _objects,
        "set_ref",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("locked")),
    )
    assert "update refused: locked" in git.put_many(
        store, [git.RefPut(local_ref, {"a": "1"}, "lock")]
    )
    monkeypatch.undo()

    # Local ref outside a git repository.
    not_repo = tmp_path / "empty"
    not_repo.mkdir()
    assert "is not a git repository" in git.put_many(
        _store(not_repo), [git.RefPut(local_ref, {"a": "1"}, "norepo")]
    )

    # Non-stale push refusal and unreachable remote ls-remote failure.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    assert "refusing to write" in git.put_many(
        store, [git.RefPut(r1, {"a": "1"}, "gone")]
    )
    with git.remote_snapshot(store):
        assert "could not be listed" in git.put_many(
            store, [git.RefPut(r1, {"a": "1"}, "gone-snap")]
        )
    # Force a push refusal with a valid snapshot.
    orig_git = store_module._git

    def fail_push(root: Path, *args: str) -> Any:
        if args and args[0] == "push":
            return type(
                "R", (), {"code": 1, "stdout": "", "stderr": "permission denied"}
            )()
        return orig_git(root, *args)

    _git(work, "remote", "set-url", "origin", str(tmp_path / "origin.git"))
    monkeypatch.setattr(store_module, "_git", fail_push)
    assert "push refused: permission denied" in git.put_many(
        store, [git.RefPut(r1, {"a": "1"}, "denied")]
    )
