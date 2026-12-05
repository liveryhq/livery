"""The state store: refusals first, then the compare-and-swap path.

Every test drives real git against a bare repository standing in for
origin, so the refusals are the transport's own words, not a fake's.
The store under test is built with a desk's policy: no CI run, the
tests' own identity, the default snapshot variable.
"""

from __future__ import annotations

import hashlib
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
from git_spawns import counting_spawns
from livery import git
from livery.git import _objects
from livery.git import _store as store_module

REF = git.NAMESPACE + "metrics"


ROWS = git.Series("rows", window=3, ci_only=False, schema=2)


# --- refusals ----------------------------------------------------------------


def test_put_refuses_a_ref_outside_the_namespace(repos: tuple[Path, Path]) -> None:
    _, work = repos
    why = git.put(_store(work), "refs/heads/main", {"a.json": "{}"}, message="m")
    assert why.startswith("refusing refs/heads/main")
    assert git.NAMESPACE in why
    assert (
        _git(work, "ls-remote", "origin", "refs/heads/main").split()[0]
        == _git(work, "rev-parse", "HEAD").strip()
    )


def test_put_refuses_without_an_origin(tmp_path: Path) -> None:
    lonely = tmp_path / "lonely"
    _git(tmp_path, "init", "-q", str(lonely))
    why = git.put(_store(lonely), REF, {"a.json": "{}"}, message="m")
    assert "could not be read" in why
    assert "origin" in why


def test_read_calls_a_missing_ref_absent(repos: tuple[Path, Path]) -> None:
    _, work = repos
    found = git.read(_store(work), REF)
    assert found == git.Read(None, None, failed=False)


def test_read_calls_an_unreachable_remote_a_failure(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    found = git.read(_store(work), REF)
    assert found.files is None and found.failed
    assert found.reason


def test_a_read_that_cannot_answer_fails_the_test_with_its_reason(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    # A failed read and an absent ref both carry no files; the helper
    # the store assertions read through tells them apart.
    _, work = repos
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    with pytest.raises(pytest.fail.Exception, match=r"the read of .+ failed: \S"):
        read_files(_store(work), REF)


def test_put_refuses_to_rewrite_from_an_unread_state(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    # The rule that protects every file the writer did not know
    # about: an unreachable ref blocks the whole-tree rewrite.
    origin, work = repos
    assert git.put(_store(work), REF, {"a.json": "1"}, message="first") == ""
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    why = git.put(_store(work), REF, {"b.json": "2"}, message="second")
    assert "could not be read" in why and "would erase" in why
    survivor = _clone(tmp_path, "survivor", origin)
    assert read_files(_store(survivor), REF) == {"a.json": "1"}


def test_a_stale_lease_re_reads_merges_and_wins(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two writers: the second reads, the first lands in between, and
    # the second's lease is stale. The server refuses atomically; the
    # retry re-reads and merges, so both files survive.
    origin, work = repos
    other = _clone(tmp_path, "other", origin)
    assert git.put(_store(work), REF, {"a.json": "1"}, message="a") == ""
    real_read = git.read
    raced = {"done": False}

    def read_then_race(root: git.StateStore, ref: str) -> git.Read:
        found = real_read(root, ref)
        if root.root == other and not raced["done"]:
            raced["done"] = True
            assert git.put(_store(work), REF, {"b.json": "2"}, message="b") == ""
        return found

    monkeypatch.setattr(store_module, "read", read_then_race)
    assert git.put(_store(other), REF, {"c.json": "3"}, message="c") == ""
    assert read_files(_store(work), REF) == {
        "a.json": "1",
        "b.json": "2",
        "c.json": "3",
    }


def test_an_exhausted_lease_names_the_other_writer(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, work = repos
    other = _clone(tmp_path, "other", origin)
    assert git.put(_store(work), REF, {"a.json": "1"}, message="a") == ""
    real_read = git.read
    counter = {"n": 0}

    def always_raced(root: git.StateStore, ref: str) -> git.Read:
        found = real_read(root, ref)
        if root.root == other:
            counter["n"] += 1
            assert (
                git.put(_store(work), REF, {f"x{counter['n']}.json": "x"}, message="x")
                == ""
            )
        return found

    monkeypatch.setattr(store_module, "read", always_raced)
    why = git.put(_store(other), REF, {"c.json": "3"}, message="c", attempts=2)
    assert "gave up" in why and "2 attempts" in why
    assert "c.json" not in (real_read(_store(work), REF).files or {})


def test_drop_of_a_missing_ref_is_already_done(repos: tuple[Path, Path]) -> None:
    _, work = repos
    assert git.drop(_store(work), REF) == ""
    assert git.drop(_store(work), "refs/heads/main").startswith("refusing")


# --- the happy path, and the properties every write keeps --------------------


def test_put_lays_files_over_the_kept_tree(repos: tuple[Path, Path]) -> None:
    _, work = repos
    assert (
        git.put(_store(work), REF, {"a.json": "1", "b.json": "2"}, message="one") == ""
    )
    assert (
        git.put(_store(work), REF, {"b.json": "22", "c.json": "3"}, message="two") == ""
    )
    found = git.read(_store(work), REF)
    assert found.files == {"a.json": "1", "b.json": "22", "c.json": "3"}
    assert found.sha == _git(work, "ls-remote", "origin", REF).split()[0]
    assert not found.failed


def test_a_window_keeps_the_newest_names(repos: tuple[Path, Path]) -> None:
    _, work = repos
    rows = {f"run-{n:04d}.json": str(n) for n in range(5)}
    assert git.put(_store(work), REF, rows, message="five", window=3) == ""
    assert read_files(_store(work), REF) == {
        "run-0002.json": "2",
        "run-0003.json": "3",
        "run-0004.json": "4",
    }


def test_the_commit_is_a_root_with_identity_and_skip_ci(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:

    _, work = repos
    assert git.put(_store(work), REF, {"a.json": "1"}, message="one") == ""
    assert git.put(_store(work), REF, {"b.json": "2"}, message="two") == ""
    _git(work, "fetch", "-q", "origin", REF)
    parents, author, email, subject = _git(
        work, "log", "-1", "--format=%P%n%an%n%ae%n%s", "FETCH_HEAD"
    ).splitlines()
    assert parents == ""  # replace-only: depth one, no history
    assert (author, email) == IDENTITY
    assert subject == "two [skip ci]"


def test_a_read_creates_no_local_ref_and_a_default_fetch_never_sees_the_namespace(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    origin, work = repos
    assert git.put(_store(work), REF, {"a.json": "1"}, message="one") == ""
    assert read_files(_store(work), REF) == {"a.json": "1"}
    assert _git(work, "for-each-ref", "refs/workshop") == ""
    fresh = _clone(tmp_path, "fresh", origin)
    _git(fresh, "fetch", "-q", "origin")
    listed = _git(fresh, "for-each-ref", "--format=%(refname)")
    assert "refs/workshop" not in listed
    assert "refs/remotes/origin/main" in listed


def test_an_absent_series_reads_as_no_rows_and_no_failure(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    assert ROWS.rows(_store(work)) == git.Rows(())
    assert ROWS.row(_store(work), "any") == (None, "")


def test_an_unreachable_series_names_itself_and_the_reason(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    found = ROWS.rows(_store(work))
    assert found.failed and found.rows == () and found.skipped == ()
    assert found.reason.startswith("the rows series could not be read: ")
    assert ROWS.row(_store(work), "any") == (None, found.reason)


def test_a_file_that_is_not_a_row_is_skipped_and_named(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    files = {
        "a": "{not json",
        "b": json.dumps({"schema": 1}),
        "c": json.dumps([1, 2]),
        "d": json.dumps({"schema": 2, "x": 1}),
    }
    assert git.put(_store(work), ROWS.ref, files, message="junk") == ""
    found = ROWS.rows(_store(work))
    assert found.skipped[0] == git.Skipped("a", "does not parse")
    assert tuple(str(item) for item in found.skipped) == (
        "a: does not parse; skipped",
        "b: schema 1, this reader speaks 2; skipped",
        "c: schema none, this reader speaks 2; skipped",
    )
    assert found.rows == (git.Row("d", {"schema": 2, "x": 1}),)
    assert not found.failed and found.reason == ""
    assert ROWS.row(_store(work), "a") == (None, "a: does not parse")
    assert ROWS.row(_store(work), "b") == (None, "b: schema 1, this reader speaks 2")
    assert ROWS.row(_store(work), "d") == (git.Row("d", {"schema": 2, "x": 1}), "")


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


def _blob_ids(work: Path) -> dict[str, str]:
    """The blob id of each file the last commit the store built holds."""
    listed = _git(work, "ls-tree", "-r", store_module.IMPORT_REF)
    return {line.split()[3]: line.split()[2] for line in listed.splitlines()}


def test_a_read_that_names_its_files_reads_those_alone_and_names_the_rest(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A series of large rows answers a reader of a few at the cost of
    # those few: a file the read passes over is named, never read.
    _, work = repos
    files = {name: json.dumps({"schema": 2, "x": name}) for name in ("a", "b", "c")}
    assert git.put(_store(work), ROWS.ref, files, message="three") == ""
    blobs = _blob_ids(work)
    asked = _object_reads(monkeypatch)
    found = ROWS.rows(_store(work), only="b".__eq__)
    assert [row.name for row in found.rows] == ["b"]
    assert found.unread == ("a", "c") and found.skipped == ()
    assert blobs["b"] in asked
    assert blobs["a"] not in asked and blobs["c"] not in asked
    named = git.read(_store(work), ROWS.ref, only=lambda _name: False)
    assert named.files == {} and named.names == ("a", "b", "c")
    # One row or one file by name reads that file alone.
    asked.clear()
    assert ROWS.row(_store(work), "c") == (git.Row("c", json.loads(files["c"])), "")
    assert ROWS.file(_store(work), "a") == (files["a"], "")
    assert blobs["b"] not in asked
    # A whole read reads every file and names them all.
    whole = git.read(_store(work), ROWS.ref)
    assert whole.files == files and whole.names == ("a", "b", "c")


def test_the_janitor_counts_a_series_without_bounds_by_name_alone(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A series with neither a window nor an age has nothing to trim, so
    # the janitor reads none of its rows to say so.
    _, work = repos
    unbounded = git.Series("open", ci_only=False, local=True)
    rows = {name: {"x": name} for name in ("a", "b")}
    assert unbounded.put(_store(work), rows, message="two") == ""
    asked = _object_reads(monkeypatch)
    lines = git.sweep(_store(work), (unbounded,), remote=False)
    assert lines == [f"  {unbounded.ref}: 2 row(s), within its bounds"]
    blobs = _blob_ids(work)
    assert not set(blobs.values()) & set(asked)


def test_a_series_refuses_blobs_without_a_directory_or_beside_a_window(
    repos: tuple[Path, Path],
) -> None:
    with pytest.raises(ValueError, match="blobs name a directory ending in a slash"):
        git.Series("kept", ci_only=False, blobs="facts")
    with pytest.raises(ValueError, match="declares no window"):
        git.Series("kept", ci_only=False, blobs="facts/", window=3)
    # A row named inside the blobs, or a blob outside them, is refused.
    _, work = repos
    kept = git.Series("kept", ci_only=False, local=True, blobs="facts/")
    for rows, blobs in (({"facts/a.json": {"x": 1}}, {}), ({}, {"a.json": "{}"})):
        why = kept.put(_store(work), rows, message="astray", blobs=blobs)
        assert why.startswith(f"refusing {kept.ref}: ")
        assert "a row lives outside the series' blobs (facts/)" in why
    assert kept.rows(_store(work)) == git.Rows(())


def test_a_series_keeps_its_blobs_as_written_and_reads_them_back_as_text(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, work = repos
    family = git.Keyed("kept", ("leg",), ci_only=False, local=True, blobs="facts/")
    kept = family.series("a")
    assert kept.blobs == "facts/"
    text = '{"statements":"1-2"}'
    why = kept.put(
        _store(work),
        {"row.json": {"x": 1}},
        message="one row, one blob",
        blobs={"facts/one.json": text},
    )
    assert why == ""
    # A blob is the text given, unstamped: its git blob id is the text's.
    blobs = _blob_ids(work)
    header = f"blob {len(text)}\0".encode()
    assert (
        blobs["facts/one.json"]
        == hashlib.sha1(header + text.encode(), usedforsecurity=False).hexdigest()
    )
    # A read never parses a blob as a row: it hands back the text of the
    # ones it accepts, and names the rest.
    found = kept.rows(_store(work))
    assert [row.name for row in found.rows] == ["row.json"] and found.skipped == ()
    assert found.blobs == {"facts/one.json": text}
    asked = _object_reads(monkeypatch)
    found = kept.rows(_store(work), only="row.json".__eq__)
    assert found.blobs == {} and found.unread == ("facts/one.json",)
    assert blobs["facts/one.json"] not in asked
    # A write lays its rows over the blobs, which stand until named.
    assert kept.put(_store(work), {"row.json": {"x": 2}}, message="again") == ""
    assert kept.rows(_store(work)).blobs == {"facts/one.json": text}
    assert kept.put(_store(work), {}, message="drop", remove=["facts/one.json"]) == ""
    assert kept.rows(_store(work)).blobs == {}
    # The janitor counts the rows alone.
    again = kept.put(_store(work), {}, message="blob", blobs={"facts/two.json": text})
    assert again == ""
    lines = git.sweep(_store(work), (family,), remote=False)
    assert lines == [f"  {kept.ref}: 1 row(s), within its bounds"]


def test_a_tree_the_checkout_lacks_fails_naming_it(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    found = store_module._tree_files(_store(work), "0" * 40)
    assert found.failed and found.files is None
    assert found.reason == f"the tree {'0' * 12} is not in the repository"


def test_a_row_written_with_carriage_returns_reads_back_as_written(
    repos: tuple[Path, Path],
) -> None:
    # A row a Windows checkout wrote with carriage returns, before blobs
    # were written without newline translation: the blobs are read from
    # the object store as bytes, so the row comes back as it is, and no
    # process starts.
    _, work = repos
    ref = git.LOCAL_NAMESPACE + "legacy"
    crlf = work / "crlf.json"
    crlf.write_bytes(b'{"schema": 2, "when": "2026-01-01T00:00:00+00:00", "x": 1}\r\n')
    # As written: hash-object given a path applies core.autocrlf, which
    # Git for Windows turns on, and would store the row with plain
    # newlines there.
    blob = _git(work, "hash-object", "-w", "--no-filters", str(crlf)).strip()
    plain = work / "plain.json"
    plain.write_bytes(b'{"schema": 2, "when": "2026-01-01T00:00:01+00:00", "x": 2}\n')
    blob2 = _git(work, "hash-object", "-w", "--no-filters", str(plain)).strip()
    # NUL-separated, as the store feeds it: a newline through a
    # text-mode stdin becomes "\r\n" on Windows and names the file "a\r".
    tree = subprocess.run(
        ["git", "mktree", "-z"],
        cwd=work,
        input=f"100644 blob {blob}\ta\x00100644 blob {blob2}\tb\x00",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    commit = _git(work, "commit-tree", tree, "-m", "legacy").strip()
    _git(work, "update-ref", ref, commit)
    with counting_spawns() as spawned:
        found = git.read(_store(work), ref)
    assert not found.failed and found.files is not None
    assert found.files["a"] == crlf.read_bytes().decode()
    assert found.files["b"] == plain.read_bytes().decode()
    assert spawned["git"] == 0, spawned
    rows = git.Series("legacy", local=True, ci_only=False, schema=2).rows(_store(work))
    assert [row.data["x"] for row in rows.rows] == [2, 1]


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
    import json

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
