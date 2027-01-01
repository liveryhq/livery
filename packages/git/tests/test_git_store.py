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
from livery import git
from livery.git import _store as store_module
from livery.git.testing import counting_spawns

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


def _blob_ids(work: Path, ref: str) -> dict[str, str]:
    """The blob id of each file the commit at *ref* holds."""
    if not ref.startswith(git.LOCAL_NAMESPACE):
        _git(work, "fetch", "-q", "origin", ref)
        target = "FETCH_HEAD"
    else:
        target = ref
    listed = _git(work, "ls-tree", "-r", target)
    return {line.split()[3]: line.split()[2] for line in listed.splitlines()}


def test_a_read_that_names_its_files_reads_those_alone_and_names_the_rest(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A series of large rows answers a reader of a few at the cost of
    # those few: a file the read passes over is named, never read.
    _, work = repos
    files = {name: json.dumps({"schema": 2, "x": name}) for name in ("a", "b", "c")}
    assert git.put(_store(work), ROWS.ref, files, message="three") == ""
    blobs = _blob_ids(work, ROWS.ref)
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
    blobs = _blob_ids(work, unbounded.ref)
    asked = _object_reads(monkeypatch)
    lines = git.sweep(_store(work), (unbounded,), remote=False)
    assert lines == [f"  {unbounded.ref}: 2 row(s), within its bounds"]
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
    blobs = _blob_ids(work, kept.ref)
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


def test_binary_series_decoders_binary_put_and_ref_merge_validation(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    st = _store(work)
    not_repo = _store(tmp_path / "not-a-git-repo")

    def _decode_row(raw: bytes) -> dict[str, object]:
        if raw == b"bad":
            raise ValueError("corrupt")
        return json.loads(raw.decode("utf-8"))  # type: ignore[no-any-return]

    decoded: list[str] = []

    def _decode_blob(name: str, raw: bytes) -> str:
        decoded.append(name)
        if name.endswith("fail.bin"):
            raise ValueError("corrupt blob")
        return raw.decode("utf-8")

    bin_series = git.Series(
        "bin-rows",
        local=True,
        ci_only=False,
        schema=2,
        blobs=("blobs/", "extra/"),
        decode_row=_decode_row,
        decode_blob=_decode_blob,
    )
    raw_blob_series = git.Series(
        "bin-raw-blobs",
        local=True,
        ci_only=False,
        schema=2,
        blobs="blobs/",
        decode_row=_decode_row,
    )

    # Absent ref & failed transport on decode_row / decode_blob paths.
    assert bin_series.rows(st) == git.Rows(())
    assert bin_series.row(st, "missing.cbor") == (None, "")
    assert bin_series.file(st, "blobs/missing.bin") == (None, "")

    failed_rows = bin_series.rows(not_repo)
    assert (
        failed_rows.failed and "bin-rows series could not be read" in failed_rows.reason
    )
    assert "bin-rows series could not be read" in bin_series.row(not_repo, "a")[1]
    assert "bin-rows series could not be read" in bin_series.file(not_repo, "a")[1]

    # Binary put: failed read refusal, window trimming, remove, and valid rows/blobs.
    assert "its current state could not be read" in git.put(
        not_repo, bin_series.ref, {"a": b"1"}, message="fail"
    )
    win_ref = git.LOCAL_NAMESPACE + "bin-win"
    assert (
        git.put(
            st,
            win_ref,
            {"a": b"\x80\x01", "b": b"\x80\x02", "c": b"\x80\x03"},
            message="win",
            window=2,
        )
        == ""
    )
    assert (
        git.put(
            st,
            win_ref,
            {"d": b"\x80\x04"},
            message="win2",
            window=2,
            remove=("b",),
        )
        == ""
    )
    win_read = git.read_bytes(st, win_ref)
    assert win_read.files == {"c": b"\x80\x03", "d": b"\x80\x04"}

    # Populate valid row, wrong-schema row, unschemed row, corrupt row, and blobs.
    assert (
        git.put(
            st,
            bin_series.ref,
            {
                "ok.bin": b'{"schema": 2, "when": "2026-12-30T00:00:00Z", "v": 7}',
                "old.bin": b'{"schema": 1}',
                "none.bin": b'{"v": 0}',
                "corrupt.bin": b"bad",
                "blobs/good.bin": b"hello",
                "extra/fail.bin": b"\xff\xfe",
            },
            message="seed bin",
        )
        == ""
    )
    listed = bin_series.rows(st)
    assert [r.name for r in listed.rows] == ["ok.bin"]
    assert len(listed.skipped) == 3
    # A blob is decoded when its text is asked for, and once.
    assert decoded == []
    assert listed.blobs["blobs/good.bin"] == listed.blobs.get("blobs/good.bin")
    assert decoded == ["blobs/good.bin"]
    assert listed.blobs.get("blobs/absent.bin") is None
    assert "extra/fail.bin" not in listed.blobs
    assert len(listed.blobs) == 1
    assert listed.blobs == {"blobs/good.bin": "hello"}
    assert listed.blob_bytes["extra/fail.bin"] == b"\xff\xfe"

    # Series.row & Series.file on decode_row / decode_blob.
    got_ok, why_ok = bin_series.row(st, "ok.bin")
    assert why_ok == "" and got_ok is not None and got_ok.data["v"] == 7
    assert bin_series.row(st, "absent.bin") == (None, "")
    assert "does not parse" in bin_series.row(st, "corrupt.bin")[1]
    assert "schema 1" in bin_series.row(st, "old.bin")[1]
    assert "schema none" in bin_series.row(st, "none.bin")[1]

    assert bin_series.file(st, "blobs/good.bin") == ("hello", "")
    assert bin_series.file(st, "blobs/absent.bin") == (None, "")
    assert "corrupt blob" in bin_series.file(st, "extra/fail.bin")[1]
    assert (
        git.put(st, bin_series.ref, {"blobs/text.txt": "hi"}, message="text on bin")
        == ""
    )
    assert bin_series.file(st, "blobs/text.txt") == ("hi", "")

    # Series with decode_row and decode_blob=None falls back to UTF-8 on text blobs.
    assert (
        git.put(
            st,
            raw_blob_series.ref,
            {
                "ok.bin": b'{"schema": 2, "v": 1}',
                "blobs/utf8.bin": b"plain",
                "blobs/raw.bin": b"\xff\xfe",
            },
            message="raw blobs",
        )
        == ""
    )
    raw_listed = raw_blob_series.rows(st)
    assert raw_listed.blobs == {"blobs/utf8.bin": "plain"}
    assert raw_listed.blob_bytes["blobs/raw.bin"] == b"\xff\xfe"

    # RefMerge requires merge or merge_bytes.
    with pytest.raises(ValueError, match="requires merge or merge_bytes"):
        git.merge_refs(
            st,
            [git.RefMerge(source="", target=win_ref, message="invalid")],
        )

    # RefMerge with merge_bytes merges binary blobs cleanly.
    merged_bin_ref = f"{git.LOCAL_NAMESPACE}merged-bin"
    assert (
        git.merge_refs(
            st,
            [
                git.RefMerge(
                    source=win_ref,
                    target=merged_bin_ref,
                    message="merge bin",
                    merge_bytes=lambda dst, src, read_blob: (
                        dict(dst),
                        {k: read_blob(oid) + b"!" for k, oid in src.items()},
                    ),
                )
            ],
        )
        == ""
    )
    assert git.read_bytes(st, merged_bin_ref).files == {
        "c": b"\x80\x03!",
        "d": b"\x80\x04!",
    }
