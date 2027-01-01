"""The state store: snapshots, published listings, and batched reads.

Every test drives real git against a bare repository standing in for
origin, so the refusals are the transport's own words, not a fake's.
The store under test is built with a desk's policy: no CI run, the
tests' own identity, the default snapshot variable.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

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
from livery.git import _store as store_module
from livery.git.testing import counting_spawns

REF = git.NAMESPACE + "metrics"

ROWS = git.Series("rows", window=3, ci_only=False, schema=2)


HALVES = git.Keyed("run", ("run", "leg"), stale_after=timedelta(hours=6))

# --- the snapshot: refusals first, then one listing for a verb ----------------


def test_a_snapshot_whose_listing_failed_fails_every_read_and_listing(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    assert ROWS.put(_store(work), {"a": {"x": 1}}, message="one") == ""
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    with git.remote_snapshot(_store(work), fetch=("rows",)):
        found = git.read(_store(work), ROWS.ref)
        assert found.failed and found.reason.startswith(
            "the remote could not be listed"
        )
        assert git.list_refs(_store(work), git.NAMESPACE) is None
        why = ROWS.put(_store(work), {"b": {"x": 2}}, message="two")
        assert "could not be read" in why and "the remote could not be listed" in why
        assert git.drop(_store(work), ROWS.ref).startswith("delete refused")


def test_a_snapshot_reads_an_absent_ref_as_absence_without_a_fetch(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    with git.remote_snapshot(_store(work)):
        with counting_spawns() as spawned:
            found = git.read(_store(work), ROWS.ref)
        assert found == git.Read(None, None, failed=False)
        assert spawned["git fetch"] == 0 and spawned["git ls-remote"] == 0
        assert git.list_refs(_store(work), git.NAMESPACE) == {}


def test_a_snapshot_lists_once_and_fetches_the_named_series_together(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    series = [
        git.Series(name, window=50, ci_only=False, schema=2)
        for name in ("alpha", "beta", "gamma")
    ]
    for item in series:
        assert item.put(_store(other), {"r": {"x": item.name}}, message=item.name) == ""
    # A checkout that holds none of the commits: one listing, one fetch.
    with (
        counting_spawns() as cold,
        git.remote_snapshot(_store(work), fetch=("alpha", "beta", "gamma")),
    ):
        for item in series:
            found = item.rows(_store(work))
            assert [row.data["x"] for row in found.rows] == [item.name]
        listed = git.list_refs(_store(work), git.NAMESPACE)
        assert listed is not None and set(listed) >= {item.ref for item in series}
    assert cold["git ls-remote"] == 1 and cold["git fetch"] == 1, cold
    # The commits are local now: one listing and no fetch at all.
    with counting_spawns() as warm, git.remote_snapshot(_store(work), fetch=("alpha",)):
        for item in series:
            assert not item.rows(_store(work)).failed
    assert warm["git ls-remote"] == 1 and warm["git fetch"] == 0, warm
    # Outside a snapshot every read fetches on its own, as before.
    with counting_spawns() as bare:
        for item in series:
            assert not item.rows(_store(work)).failed
    assert bare["git fetch"] == 3


def test_a_write_inside_a_snapshot_re_lists_on_a_stale_lease_and_records_its_sha(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    assert ROWS.put(_store(work), {"a": {"x": 1}}, message="one") == ""
    with git.remote_snapshot(_store(work), fetch=("rows",)):
        assert [row.name for row in ROWS.rows(_store(work)).rows] == ["a"]
        # Another writer moves the ref after the listing.
        assert ROWS.put(_store(other), {"b": {"x": 2}}, message="two") == ""
        with counting_spawns() as spawned:
            assert ROWS.put(_store(work), {"c": {"x": 3}}, message="three") == ""
        assert spawned["git ls-remote"] == 1  # the re-listing alone, no readback
        # The write merged the other writer's row and recorded its own sha.
        found = ROWS.rows(_store(work))
        assert sorted(row.name for row in found.rows) == ["a", "b", "c"]
        assert found.rows[0].name == "c"
        listed = git.list_refs(_store(work), ROWS.ref)
        assert (
            listed is not None
            and listed[ROWS.ref] == git.read(_store(work), ROWS.ref).sha
        )


def test_a_read_of_a_ref_the_remote_moved_past_the_listing_takes_the_current_commit(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    # A clone made before the store's first write holds none of its
    # commits (a local clone copies the whole object store, so the
    # order matters): the listing names the ref's commit, and the
    # read has to fetch it.
    fresh = _clone(tmp_path, "fresh", tmp_path / "origin.git")
    assert ROWS.put(_store(work), {"a": {"x": 1}}, message="one") == ""
    with git.remote_snapshot(_store(fresh)):
        # Another writer moves the ref between the listing and the read,
        # so a fetch by the ref's name brings the new commit and not
        # the listed one; a read of the listed sha would fail with
        # git's "not a tree object".
        assert ROWS.put(_store(other), {"b": {"x": 2}}, message="two") == ""
        with counting_spawns() as spawned:
            found = ROWS.rows(_store(fresh))
        assert not found.failed, found.reason
        assert sorted(row.name for row in found.rows) == ["a", "b"]
        assert found.rows[0].name == "b"
        # One fetch, and one listing again for the moved ref.
        assert spawned["git fetch"] == 1 and spawned["git ls-remote"] == 1, spawned
        # A write inside leases on the current commit and lands.
        assert ROWS.put(_store(fresh), {"c": {"x": 3}}, message="three") == ""
    assert sorted(row.name for row in ROWS.rows(_store(fresh)).rows) == ["a", "b", "c"]


def test_a_published_listing_opened_after_a_move_reads_the_current_rows(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The CI shape: the job runner lists once, an earlier run's gate
    # job moves a ref a second later, and an entry opens the published
    # listing naming the family it prefetches.
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    fresh = _clone(tmp_path, "fresh", tmp_path / "origin.git")
    assert ROWS.put(_store(work), {"a": {"x": 1}}, message="one") == ""
    monkeypatch.delenv("WORKSHOP_SNAPSHOT", raising=False)
    with git.remote_snapshot(_store(fresh), publish=True) as named:
        assert named is not None
        monkeypatch.setenv("WORKSHOP_SNAPSHOT", named)
        assert ROWS.put(_store(other), {"b": {"x": 2}}, message="two") == ""
        store_module._SNAPSHOTS.clear()
        with git.remote_snapshot(_store(fresh), fetch=("rows",)):
            found = ROWS.rows(_store(fresh))
            assert not found.failed, found.reason
            assert found.rows[0].name == "b"
        monkeypatch.delenv("WORKSHOP_SNAPSHOT")


def test_the_listing_carries_the_branches_and_only_them_beside_the_store(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    with counting_spawns() as spawned, git.remote_snapshot(_store(work)):
        heads = git.list_refs(_store(work), "refs/heads/")
        assert heads is not None and "refs/heads/main" in heads
        assert git.list_refs(_store(work), "refs/heads/nowhere") == {}
        # A namespace the listing did not take is asked for on its own.
        assert git.list_refs(_store(work), "refs/tags/") == {}
    assert spawned["git ls-remote"] == 2  # the snapshot's, and the tags'


def test_a_published_snapshot_serves_the_children_and_carries_their_writes(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as _json

    _, work = repos
    monkeypatch.delenv("WORKSHOP_SNAPSHOT", raising=False)
    assert ROWS.put(_store(work), {"a": {"x": 1}}, message="one") == ""
    with git.remote_snapshot(_store(work), publish=True) as named:
        assert named is not None
        # The parent hands the path to its children; a child is
        # its own process in truth, so here the variable is set by
        # hand for the blocks below.
        monkeypatch.setenv("WORKSHOP_SNAPSHOT", named)
        published = _json.loads(Path(named).read_text("utf-8"))
        assert (
            published["root"] == str(work.resolve()) and ROWS.ref in published["refs"]
        )
        # A child: the same checkout, its own process in truth, its own
        # block here; it lists nothing and reads what the file says.
        store_module._SNAPSHOTS.clear()
        with (
            counting_spawns() as child,
            git.remote_snapshot(_store(work), fetch=("rows",)),
        ):
            assert [row.name for row in ROWS.rows(_store(work)).rows] == ["a"]
            assert ROWS.put(_store(work), {"b": {"x": 2}}, message="two") == ""
        assert child["git ls-remote"] == 0, child
        # The child's write reached the file for the entries after it.
        after = _json.loads(Path(named).read_text("utf-8"))
        assert after["refs"][ROWS.ref] != published["refs"][ROWS.ref]
        store_module._SNAPSHOTS.clear()
        with counting_spawns() as next_child, git.remote_snapshot(_store(work)):
            assert [row.name for row in ROWS.rows(_store(work)).rows] == ["b", "a"]
        assert next_child["git ls-remote"] == 0 and next_child["git fetch"] == 0
        # A child that writes or drops outside remote_snapshot still keeps the
        # published file current for the entries after it.
        store_module._SNAPSHOTS.clear()
        assert ROWS.put(_store(work), {"c": {"x": 3}}, message="three") == ""
        with counting_spawns() as after_put, git.remote_snapshot(_store(work)):
            assert [row.name for row in ROWS.rows(_store(work)).rows] == ["c", "b", "a"]
        assert after_put["git ls-remote"] == 0 and after_put["git fetch"] == 0
        store_module._SNAPSHOTS.clear()
        assert git.drop(_store(work), ROWS.ref) == ""
        with counting_spawns() as after_drop, git.remote_snapshot(_store(work)):
            assert ROWS.rows(_store(work)).rows == ()
        assert after_drop["git ls-remote"] == 0 and after_drop["git fetch"] == 0
        monkeypatch.delenv("WORKSHOP_SNAPSHOT")
    assert not Path(named).exists()


def test_a_published_snapshot_that_cannot_be_read_or_is_anothers_counts_as_none(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, work = repos
    assert ROWS.put(_store(work), {"a": {"x": 1}}, message="one") == ""
    corrupt = tmp_path / "snapshot.json"
    corrupt.write_text("{not json")
    monkeypatch.setenv("WORKSHOP_SNAPSHOT", str(corrupt))
    with counting_spawns() as spawned, git.remote_snapshot(_store(work)):
        assert [row.name for row in ROWS.rows(_store(work)).rows] == ["a"]
    assert spawned["git ls-remote"] == 1
    other = tmp_path / "other.json"
    other.write_text('{"root": "/elsewhere", "refs": {}, "local": []}')
    monkeypatch.setenv("WORKSHOP_SNAPSHOT", str(other))
    with counting_spawns() as spawned, git.remote_snapshot(_store(work)):
        assert [row.name for row in ROWS.rows(_store(work)).rows] == ["a"]
    assert spawned["git ls-remote"] == 1
    # A parent whose listing failed publishes nothing.
    monkeypatch.delenv("WORKSHOP_SNAPSHOT")
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    with git.remote_snapshot(_store(work), publish=True) as named:
        assert named is None


def test_a_drop_inside_a_snapshot_forgets_the_ref_and_nesting_shares_the_listing(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    assert ROWS.put(_store(work), {"a": {"x": 1}}, message="one") == ""
    with counting_spawns() as spawned, git.remote_snapshot(_store(work)):
        with git.remote_snapshot(_store(work)):  # nested: the outer listing serves
            assert git.list_refs(_store(work), ROWS.ref) is not None
        assert git.drop(_store(work), ROWS.ref) == ""
        assert git.list_refs(_store(work), ROWS.ref) == {}
        assert git.read(_store(work), ROWS.ref) == git.Read(None, None, failed=False)
    assert spawned["git ls-remote"] == 1
    # The block is closed: the direct path again, and the ref is gone.
    assert git.read(_store(work), ROWS.ref) == git.Read(None, None, failed=False)


def test_put_stamps_the_schema_and_the_time_over_what_a_row_carries(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    assert ROWS.put(_store(work), {"first": {"x": 1}}, message="one") == ""
    late = {"second": {"schema": 99, "when": "never"}}
    assert ROWS.put(_store(work), late, message="two") == ""
    found = ROWS.rows(_store(work))
    assert [row.name for row in found.rows] == ["second", "first"]
    assert all(row.data["schema"] == 2 for row in found.rows)
    assert found.rows[0].when > found.rows[1].when > "2026"


def test_put_removes_the_named_rows_and_keeps_the_rest(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    assert (
        ROWS.put(
            _store(work), {"a": {"x": 1}, "b": {"x": 2}, "c": {"x": 3}}, message="three"
        )
        == ""
    )
    # A record replaced in place: one row fresh, one removed, one
    # standing with the stamp it had.
    before = {row.name: row.when for row in ROWS.rows(_store(work)).rows}
    assert (
        ROWS.put(_store(work), {"a": {"x": 11}}, message="again", remove=["b", "gone"])
        == ""
    )
    found = ROWS.rows(_store(work))
    assert {row.name: row.data["x"] for row in found.rows} == {"a": 11, "c": 3}
    stamps = {row.name: row.when for row in found.rows}
    assert stamps["c"] == before["c"] and stamps["a"] > before["a"]


def test_the_window_keeps_the_newest_rows_by_their_stamps_not_their_names(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    # The newest row has the smallest name: a name order would evict it.
    for name in ("zz", "mm", "aa", "00"):
        assert ROWS.put(_store(work), {name: {}}, message=name) == ""
    assert [row.name for row in ROWS.rows(_store(work)).rows] == ["00", "aa", "mm"]


# --- the batch is the only way a read reaches origin --------------------------


def test_a_read_inside_a_snapshot_brings_the_refs_key_group_in_one_fetch(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    family = git.Keyed("fam", ("leg", "unit"), ci_only=False)
    keys = [("a", "x"), ("a", "y"), ("b", "x"), ("b", "y")]
    for key in keys:
        assert (
            family.series(*key).put(_store(other), {"r": {"k": key}}, message="m") == ""
        )
    # A single series beside the keys, one level up: its own group.
    marks = git.Series("fam/marks", ci_only=False)
    assert marks.put(_store(other), {"r": {"m": 1}}, message="marks") == ""
    with git.remote_snapshot(_store(work)), counting_spawns() as spawned:
        assert [row.name for row in marks.rows(_store(work)).rows] == ["r"]
        assert spawned["git fetch"] == 1
        # A key's read brings its siblings under the same parent; the
        # sibling's read then answers from the object store.
        expected = {("a", "x"): 2, ("a", "y"): 2, ("b", "x"): 3, ("b", "y"): 3}
        for key in keys:
            found = family.series(*key).rows(_store(work))
            assert [row.data["k"] for row in found.rows] == [list(key)], key
            assert spawned["git fetch"] == expected[key], (key, spawned)


def test_a_snapshot_names_a_prefix_of_another_namespace_in_full(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    traces = git.Keyed(
        "tr", ("run", "leg"), ci_only=False, namespace=git.TRACE_NAMESPACE
    )
    for key in (("1", "a"), ("1", "b"), ("2", "a")):
        assert traces.series(*key).put(_store(other), {"r": {}}, message="m") == ""
    with (
        counting_spawns() as spawned,
        git.remote_snapshot(_store(work), fetch=(traces.prefix,)),
    ):
        assert spawned["git fetch"] == 1
        for key in (("1", "a"), ("1", "b"), ("2", "a")):
            assert not traces.series(*key).rows(_store(work)).failed
        assert spawned["git fetch"] == 1, spawned


def test_a_block_inside_another_brings_what_it_names(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    series = [git.Series(name, ci_only=False) for name in ("alpha", "beta", "gamma")]
    for item in series:
        assert item.put(_store(other), {"r": {"x": item.name}}, message=item.name) == ""
    with (
        git.remote_snapshot(_store(work), fetch=("alpha",)),
        counting_spawns() as inner,
    ):
        with git.remote_snapshot(_store(work), fetch=("beta", "gamma")):
            assert inner["git fetch"] == 1
            for item in series[1:]:
                assert [row.data["x"] for row in item.rows(_store(work)).rows] == [
                    item.name
                ]
        assert inner["git fetch"] == 1 and inner["git ls-remote"] == 0, inner


def test_the_janitor_reads_a_familys_commit_times_in_one_fetch_and_one_log(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    family = git.Keyed(
        "halves", ("run", "leg"), ci_only=False, stale_after=timedelta(hours=6)
    )
    keys = [(str(run), leg) for run in (1, 2, 3) for leg in ("a", "b")]
    for key in keys:
        assert family.series(*key).put(_store(other), {"r": {}}, message="m") == ""
    # The fallback first: no block open, the sweep opens its own, so
    # the keys are listed once, their commits brought in one fetch,
    # and their times and rows read from the object store.
    with counting_spawns() as bare:
        lines = git.sweep(_store(work), (family,), remote=True, dry_run=True)
    assert len(lines) == len(keys) and all("within its bounds" in x for x in lines)
    assert bare["git fetch"] == 1 and bare["git ls-remote"] == 1, bare
    assert bare["git"] == 2, bare
    # Inside a caller's block, from a checkout holding none of the
    # commits (a clone over the wire brings the branches alone): one
    # fetch, and no listing beyond the block's own.
    cold = tmp_path / "cold"
    _git(tmp_path, "clone", "-q", "--no-local", str(tmp_path / "origin.git"), str(cold))
    with git.remote_snapshot(_store(cold)), counting_spawns() as snap:
        lines = git.sweep(_store(cold), (family,), remote=True, dry_run=True)
    assert len(lines) == len(keys) and all("within its bounds" in x for x in lines)
    assert snap["git fetch"] == 1 and snap["git"] == 1, snap
    assert snap["git ls-remote"] == 0, snap


def test_a_local_familys_commit_times_are_read_in_one_call_and_no_fetch(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, work = repos
    family = git.Keyed(
        "aged",
        ("run", "leg"),
        ci_only=False,
        local=True,
        stale_after=timedelta(hours=6),
    )
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-01T00:00:00Z")
    assert family.series("1", "a").put(_store(work), {"r": {}}, message="old") == ""
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    monkeypatch.delenv("GIT_AUTHOR_DATE")
    assert family.series("2", "a").put(_store(work), {"r": {}}, message="young") == ""
    with counting_spawns() as spawned:
        lines = git.sweep(_store(work), (family,), remote=False)
    # The keys are listed and every key's commit time read in-process.
    assert spawned["git"] == 0, spawned
    old, young = family.series("1", "a").ref, family.series("2", "a").ref
    assert any(line.startswith(f"  {old}: ") and "dropped" in line for line in lines)
    assert f"  {young}: 1 row(s), within its bounds" in lines
