"""The state store: keyed families, local scope, and the janitor sweep.

Every test drives real git against a bare repository standing in for
origin, so the refusals are the transport's own words, not a fake's.
The store under test is built with a desk's policy: no CI run, the
tests' own identity, the default snapshot variable.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from git_seeds import (
    clone as _clone,
)
from git_seeds import (
    read_files,
    repos_fixture,  # noqa: F401
)
from git_seeds import (
    run_git as _git,
)
from git_seeds import (
    store_of as _store,
)
from livery import git
from livery.git import _store as store_module

REF = git.NAMESPACE + "metrics"

ROWS = git.Series("rows", window=3, ci_only=False, schema=2)


# --- keyed families: refusals first -------------------------------------------

FAMILY = git.Keyed("family", ("leg", "package"), window=2, ci_only=False)


def test_a_family_refuses_a_key_of_the_wrong_arity_and_makes_safe_refs() -> None:
    with pytest.raises(ValueError, match="keyed by leg, package; got 1 part"):
        FAMILY.series("one")
    series = FAMILY.series("check-ubuntu-3.14", "livery/forge")
    assert series.ref == "refs/workshop/family/check-ubuntu-3-14/livery-forge"
    assert series.window == 2 and not series.ci_only and series.schema == 1


def test_a_family_that_cannot_be_listed_says_so(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    assert FAMILY.listed(_store(work)) is None


def test_a_family_lists_its_keys_and_leaves_other_refs_out(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    assert FAMILY.listed(_store(work)) == []
    for leg, package in (("b", "y"), ("a", "x"), ("a", "y")):
        assert (
            FAMILY.series(leg, package).put(_store(work), {"r": {}}, message="m") == ""
        )
    # A ref of another arity under the prefix (the marks beside the
    # coverage families) is not the family's.
    assert git.put(_store(work), FAMILY.prefix + "marks", {"m": "1"}, message="s") == ""
    assert FAMILY.listed(_store(work)) == [("a", "x"), ("a", "y"), ("b", "y")]
    assert FAMILY.listed(_store(work), "a") == [("a", "x"), ("a", "y")]


# --- the local scope: refusals first ------------------------------------------

LOCAL = git.Series("local-rows", window=2, ci_only=False, local=True)


def test_a_local_read_outside_a_repository_is_a_failure_with_git_words(
    tmp_path: Path,
) -> None:
    found = LOCAL.rows(_store(tmp_path))
    assert found.failed and "not a git repository" in found.reason
    assert "could not be read" in LOCAL.put(_store(tmp_path), {"r": {}}, message="m")


def test_a_local_put_never_reaches_the_remote_and_a_fresh_clone_starts_empty(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    origin, work = repos
    assert LOCAL.ref == "refs/workshop-local/local-rows"
    assert LOCAL.put(_store(work), {"r": {"x": 1}}, message="local") == ""
    _git(work, "push", "-q", "origin", "main")
    assert "workshop-local" not in _git(work, "ls-remote", "origin")
    assert LOCAL.rows(_store(_clone(tmp_path, "fresh", origin))) == git.Rows(())
    assert [row.name for row in LOCAL.rows(_store(work)).rows] == ["r"]


def test_worktrees_share_the_local_series_and_the_window_holds(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    tree = tmp_path / "tree"
    _git(work, "worktree", "add", "-q", "-b", "side", str(tree))
    assert LOCAL.put(_store(tree), {"from-tree": {}}, message="t") == ""
    assert [row.name for row in LOCAL.rows(_store(work)).rows] == ["from-tree"]
    assert LOCAL.put(_store(work), {"from-work": {}}, message="w") == ""
    assert LOCAL.put(_store(work), {"newest": {}}, message="n") == ""
    assert [row.name for row in LOCAL.rows(_store(tree)).rows] == [
        "newest",
        "from-work",
    ]


def test_a_local_write_that_lost_the_race_re_reads_and_wins(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, work = repos
    ref = git.LOCAL_NAMESPACE + "race"
    assert git.put(_store(work), ref, {"a": "{}"}, message="a") == ""
    real_read = git.read
    raced = {"done": False}

    def read_then_race(root: git.StateStore, name: str) -> git.Read:
        found = real_read(root, name)
        if not raced["done"]:
            raced["done"] = True
            assert git.put(_store(work), ref, {"b": "{}"}, message="b") == ""
        return found

    monkeypatch.setattr(store_module, "read", read_then_race)
    assert git.put(_store(work), ref, {"c": "{}"}, message="c") == ""
    assert set(real_read(_store(work), ref).files or {}) == {"a", "b", "c"}


def test_a_local_drop_is_idempotent_and_a_local_family_lists_its_keys(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    family = git.Keyed("local-family", ("a", "b"), ci_only=False, local=True)
    assert family.listed(_store(work)) == []
    for key in (("x", "y"), ("x", "z")):
        assert family.series(*key).put(_store(work), {"r": {}}, message="m") == ""
    assert family.listed(_store(work)) == [("x", "y"), ("x", "z")]
    assert family.listed(_store(work), "x") == [("x", "y"), ("x", "z")]
    ref = family.series("x", "y").ref
    assert ref == "refs/workshop-local/local-family/x/y"
    assert git.drop(_store(work), ref) == ""
    assert git.drop(_store(work), ref) == ""
    assert family.listed(_store(work)) == [("x", "z")]


# --- the janitor: refusals first ------------------------------------------------

HALVES = git.Keyed("run", ("run", "leg"), stale_after=timedelta(hours=6))
BOUNDED = git.Series(
    "bounded", window=3, ci_only=False, local=True, age=timedelta(days=7)
)


def _stamped(when: datetime) -> str:
    return json.dumps({"schema": 1, "when": when.isoformat()})


def _unknown(root: Path) -> set[tuple[str, ...]] | None:
    return None


def _only_a_x(root: Path) -> set[tuple[str, ...]] | None:
    keys: set[tuple[str, ...]] = {("a", "x")}
    return keys


def test_the_janitor_never_touches_a_remote_series_from_a_machine(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    remote = git.Series("remote-rows", window=1, ci_only=False)
    files = {f"r{n}": _stamped(datetime(2026, 1, n, tzinfo=UTC)) for n in range(1, 4)}
    assert git.put(_store(work), remote.ref, files, message="three") == ""
    lines = git.sweep(_store(work), (remote, HALVES), remote=False)
    assert lines == ["  remote series: swept inside CI, never from a machine"]
    assert len(git.read(_store(work), remote.ref).files or {}) == 3


def test_a_family_that_cannot_be_listed_drops_nothing_and_says_so(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    lines = git.sweep(_store(work), (HALVES,), remote=True)
    assert lines == [f"  {git.RUN_PREFIX}*: could not be listed; nothing swept"]


def test_a_family_whose_current_keys_cannot_be_told_drops_no_orphan(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    family = git.Keyed("fam", ("leg", "unit"), ci_only=False, current=_unknown)
    assert family.series("a", "x").put(_store(work), {"r": {}}, message="m") == ""
    lines = git.sweep(_store(work), (family,), remote=True)
    assert lines[0] == (
        f"  {family.prefix}*: the current keys could not be told; no orphan dropped"
    )
    assert family.listed(_store(work)) == [("a", "x")]


def test_the_janitor_drops_stale_halves_and_keeps_young_ones(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, work = repos
    old, young = HALVES.series("11", "check-a"), HALVES.series("12", "check-a")
    half = json.dumps({"schema": 1, "job": "check"})
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-01T00:00:00Z")
    assert git.put(_store(work), old.ref, {"row.json": half}, message="old") == ""
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    monkeypatch.delenv("GIT_AUTHOR_DATE")
    assert git.put(_store(work), young.ref, {"row.json": half}, message="young") == ""
    # A half spelled before the family made its parts ref-safe is
    # listed as its ref spells it and dropped by that ref.
    dotted = git.RUN_PREFIX + "10/check-a-3.14"
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-01T00:00:00Z")
    assert git.put(_store(work), dotted, {"row.json": half}, message="dotted") == ""
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    monkeypatch.delenv("GIT_AUTHOR_DATE")
    assert HALVES.at("10", "check-a-3.14").ref == dotted
    said = git.sweep(_store(work), (HALVES,), remote=True, dry_run=True)
    assert any(
        line.startswith(f"  {dotted}: ") and "would drop" in line for line in said
    )
    assert any(
        line.startswith(f"  {old.ref}: ")
        and line.endswith("old, past 6.0h; would drop")
        for line in said
    )
    assert read_files(_store(work), old.ref) == {"row.json": half}
    lines = git.sweep(_store(work), (HALVES,), remote=True)
    assert any(
        line.startswith(f"  {old.ref}: ") and line.endswith("; dropped")
        for line in lines
    )
    assert f"  {young.ref}: 1 row(s), within its bounds" in lines
    assert read_files(_store(work), old.ref) is None
    assert read_files(_store(work), dotted) is None
    assert read_files(_store(work), young.ref) == {"row.json": half}
    # Re-running is the recovery procedure: the second sweep drops nothing.
    again = git.sweep(_store(work), (HALVES,), remote=True)
    assert not any(line.endswith("dropped") for line in again)


def test_the_janitor_trims_a_window_and_ages_rows_and_a_dry_run_only_says(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    now = datetime.now(UTC)
    files = {
        "old1": _stamped(now - timedelta(days=9)),
        "old2": _stamped(now - timedelta(days=8)),
        "n4": _stamped(now - timedelta(hours=4)),
        "n3": _stamped(now - timedelta(hours=3)),
        "n2": _stamped(now - timedelta(hours=2)),
        "n1": _stamped(now - timedelta(hours=1)),
    }
    assert git.put(_store(work), BOUNDED.ref, files, message="six") == ""
    said = git.sweep(_store(work), (BOUNDED,), remote=False, dry_run=True)
    assert said == [
        f"  {BOUNDED.ref}: would drop 2 row(s) older than 7 day(s)",
        f"  {BOUNDED.ref}: would drop 1 file(s) beyond its window of 3",
    ]
    assert set(git.read(_store(work), BOUNDED.ref).files or {}) == set(files)
    done = git.sweep(_store(work), (BOUNDED,), remote=False)
    assert done == [
        f"  {BOUNDED.ref}: dropped 2 row(s) older than 7 day(s)",
        f"  {BOUNDED.ref}: dropped 1 file(s) beyond its window of 3",
    ]
    assert set(git.read(_store(work), BOUNDED.ref).files or {}) == {"n1", "n2", "n3"}
    assert git.sweep(_store(work), (BOUNDED,), remote=False) == [
        f"  {BOUNDED.ref}: 3 row(s), within its bounds"
    ]


def test_a_lingering_family_keeps_a_gone_key_for_a_run_in_flight_then_drops_it(
    repos: tuple[Path, Path],
) -> None:
    # The refusal first: a branch's coverage record is read by main's run
    # for the squash that merged it, after the merge deleted the branch,
    # so a key the world no longer produces stays for the family's linger
    # and goes only once it is older than that.
    _, work = repos
    family = git.Keyed(
        "cov",
        ("leg", "unit"),
        window=2,
        ci_only=False,
        current=_only_a_x,
        linger=timedelta(hours=1),
    )
    for key in (("a", "x"), ("b", "x")):
        assert family.series(*key).put(_store(work), {"r": {}}, message="m") == ""
    gone = family.series("b", "x").ref
    kept = git.sweep(_store(work), (family,), remote=True)
    assert any(
        line.startswith(f"  {gone}: no current leg and unit produces it; kept ")
        and "into the 1.0h a run in flight may still need it" in line
        for line in kept
    )
    assert family.listed(_store(work)) == [("a", "x"), ("b", "x")]
    later = datetime.now(UTC) + timedelta(hours=2)
    done = git.sweep(_store(work), (family,), remote=True, now=later)
    assert f"  {gone}: no current leg and unit produces it; dropped" in done
    assert family.listed(_store(work)) == [("a", "x")]


def test_the_janitor_drops_a_key_no_current_producer_makes_and_keeps_the_rest(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    family = git.Keyed(
        "cov", ("leg", "unit"), window=2, ci_only=False, current=_only_a_x
    )
    for key in (("a", "x"), ("b", "x")):
        assert family.series(*key).put(_store(work), {"r": {}}, message="m") == ""
    gone = family.series("b", "x").ref
    said = git.sweep(_store(work), (family,), remote=True, dry_run=True)
    assert f"  {gone}: no current leg and unit produces it; would drop" in said
    assert family.listed(_store(work)) == [("a", "x"), ("b", "x")]
    done = git.sweep(_store(work), (family,), remote=True)
    assert f"  {gone}: no current leg and unit produces it; dropped" in done
    assert f"  {family.series('a', 'x').ref}: 1 row(s), within its bounds" in done
    assert family.listed(_store(work)) == [("a", "x")]
