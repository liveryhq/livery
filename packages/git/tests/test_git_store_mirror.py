"""The state store: fetch_store mirrors and offline fetched snapshots.

Every test drives real git against a bare repository standing in for
origin, so the refusals are the transport's own words, not a fake's.
The store under test is built with a desk's policy: no CI run, the
tests' own identity, the default snapshot variable.
"""

from __future__ import annotations

import json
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
from livery.git import _store as store_module
from livery.git.testing import counting_spawns

REF = git.NAMESPACE + "metrics"

ROWS = git.Series("rows", window=3, ci_only=False, schema=2)


def test_the_fetched_snapshot_fails_every_read_until_the_store_was_fetched(
    repos: tuple[Path, Path],
) -> None:
    """Never fetched reads as unreachable, naming the sync, and never as absence."""
    _, work = repos
    with counting_spawns() as spawned, git.fetched_snapshot(_store(work)):
        found = git.read(_store(work), REF)
        assert found.failed
        assert "has not been fetched" in found.reason and "sync`" in found.reason
        assert git.list_refs(_store(work), git.NAMESPACE) is None
        rows = git.Series("metrics", window=50, ci_only=False).rows(_store(work))
        assert rows.failed and "has not been fetched" in rows.reason
    assert spawned["git fetch"] == 0 and spawned["git ls-remote"] == 0


def test_a_read_outside_the_mirror_fails_naming_the_ref_and_the_scope(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    """The mirror holds the named series alone: any other remote ref is no absence."""
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    alpha = git.Series("alpha", window=50, ci_only=False)
    family = git.Keyed("fam", ("leg", "unit"), ci_only=False)
    key = family.series("a", "x")
    assert alpha.put(_store(other), {"r": {"x": "alpha"}}, message="alpha") == ""
    assert key.put(_store(other), {"r": {"x": "fam"}}, message="fam") == ""
    assert git.fetch_store(_store(work), series=("alpha", "beta"))[:2] == (1, "")
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    with counting_spawns() as spawned, git.fetched_snapshot(_store(work)):
        # A family's series origin holds is outside the mirror: the
        # reason names the ref, the mirror's scope, and the sync.
        found = key.rows(_store(work))
        assert found.failed and not found.rows
        assert key.ref in found.reason
        assert "alpha, beta" in found.reason and "sync`" in found.reason
        one, why = key.row(_store(work), "r")
        assert one is None and key.ref in why
        # So is a trace, which no fetch mirrors.
        trace = git.read(_store(work), git.TRACE_NAMESPACE + "about/abc")
        assert trace.failed and trace.reason.startswith(git.TRACE_NAMESPACE)
        # A named series origin holds no ref for yet is absence.
        beta = git.Series("beta", window=50, ci_only=False)
        assert git.read(_store(work), beta.ref) == git.Read(None, None, failed=False)
        assert not beta.rows(_store(work)).failed
    assert spawned["git fetch"] == 0 and spawned["git ls-remote"] == 0


def test_a_listing_under_a_prefix_the_mirror_does_not_hold_is_unlistable_not_empty(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    alpha = git.Series("alpha", window=50, ci_only=False)
    family = git.Keyed("fam", ("leg", "unit"), ci_only=False)
    assert alpha.put(_store(other), {"r": {"x": "alpha"}}, message="alpha") == ""
    assert family.series("a", "x").put(_store(other), {"r": {}}, message="fam") == ""
    assert git.fetch_store(_store(work), series=("alpha",))[:2] == (1, "")
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    with counting_spawns() as spawned, git.fetched_snapshot(_store(work)):
        # The family's keys, the whole namespace and the traces: none
        # of them is the mirror's to answer.
        assert family.listed(_store(work)) is None
        assert git.list_refs(_store(work), git.NAMESPACE) is None
        assert git.list_refs(_store(work), git.TRACE_NAMESPACE) is None
        # A prefix at a mirrored series answers, and so do the branches.
        listed = git.list_refs(_store(work), alpha.ref)
        assert listed is not None and set(listed) == {alpha.ref}
        heads = git.list_refs(_store(work), "refs/heads/")
        assert heads is not None and set(heads) == {"refs/heads/main"}
    assert spawned["git fetch"] == 0 and spawned["git ls-remote"] == 0


def test_a_stamp_of_another_schema_or_naming_no_series_reads_as_not_fetched(
    repos: tuple[Path, Path],
) -> None:
    """The gate names the sync, which takes the mirror again under this scope."""
    _, work = repos
    assert git.fetch_store(_store(work), series=("alpha",))[:2] == (0, "")
    older = git.Series("fetched", window=1, ci_only=False, schema=1, local=True)
    assert older.put(_store(work), {"origin": {"refs": 3}}, message="old") == ""
    with counting_spawns() as spawned, git.fetched_snapshot(_store(work)):
        found = git.read(_store(work), REF)
        assert found.failed
        assert "has not been fetched" in found.reason and "sync`" in found.reason
        assert git.list_refs(_store(work), git.NAMESPACE + "alpha") is None
    assert spawned["git fetch"] == 0 and spawned["git ls-remote"] == 0
    # A row of the schema that names no series, or names one that is
    # not a name, reads the same way.
    for series in (None, ["alpha", 7]):
        row: dict[str, Any] = {"schema": git.FETCHED.schema, "refs": 0, "when": "2026"}
        if series is not None:
            row["series"] = series
        bare = json.dumps(row)
        assert (
            git.put(_store(work), git.FETCHED.ref, {"origin": bare}, message="x") == ""
        )
        with git.fetched_snapshot(_store(work)):
            found = git.read(_store(work), REF)
        assert found.failed
        assert "has not been fetched" in found.reason and "sync`" in found.reason
    # The sync's own stamp reads again.
    assert git.fetch_store(_store(work), series=("alpha",))[:2] == (0, "")
    with git.fetched_snapshot(_store(work)):
        assert not git.read(_store(work), git.NAMESPACE + "alpha").failed


def test_fetch_store_takes_out_of_the_mirror_what_a_wider_fetch_left(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    """A whole-namespace mirror holds a family's refs; the next fetch drops them."""
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    alpha = git.Series("alpha", window=50, ci_only=False)
    family = git.Keyed("fam", ("leg", "unit"), ci_only=False)
    assert alpha.put(_store(other), {"r": {"x": "alpha"}}, message="alpha") == ""
    assert family.series("a", "x").put(_store(other), {"r": {}}, message="fam") == ""
    _git(
        work,
        "fetch",
        "--quiet",
        "origin",
        f"+{git.NAMESPACE}*:{git.FETCHED_NAMESPACE}*",
    )
    wider = git.list_refs(_store(work), git.FETCHED_NAMESPACE)
    assert wider is not None and len(wider) == 2
    # The family's ref goes, and counts as a change; alpha stands.
    assert git.fetch_store(_store(work), series=("alpha",)) == git.Fetched(1, "", 1)
    assert git.list_refs(_store(work), git.FETCHED_NAMESPACE) == {
        git.FETCHED_NAMESPACE + "alpha": wider[git.FETCHED_NAMESPACE + "alpha"]
    }
    # Origin keeps the family: the mirror alone was pruned.
    assert family.listed(_store(work)) == [("a", "x")]
    # Named no series and no branches, nothing is fetched and the
    # mirror is emptied; the stamp names no series.
    with counting_spawns() as spawned:
        assert git.fetch_store(_store(work), series=()) == git.Fetched(0, "", 1)
    assert spawned["git fetch"] == 0
    assert git.list_refs(_store(work), git.FETCHED_NAMESPACE) == {}
    stamped, why = git.FETCHED.row(_store(work), "origin")
    assert why == "" and stamped is not None and stamped.data["series"] == []


def test_fetch_store_mirrors_the_named_series_alone_prunes_and_stamps(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    alpha = git.Series("alpha", window=50, ci_only=False)
    beta = git.Series("beta", window=50, ci_only=False)
    family = git.Keyed("fam", ("leg", "unit"), ci_only=False)
    for item in (alpha, beta, family.series("a", "x")):
        assert item.put(_store(other), {"r": {"x": item.name}}, message=item.name) == ""
    # Two of the three named series exist on origin; the family never
    # comes, and a series origin holds no ref for costs nothing.
    with counting_spawns() as spawned:
        assert git.fetch_store(_store(work), series=("beta", "alpha", "gamma"))[:2] == (
            2,
            "",
        )
    assert spawned["git fetch"] == 1 and spawned["git ls-remote"] == 0
    mirrored = git.list_refs(_store(work), git.FETCHED_NAMESPACE)
    assert mirrored is not None and set(mirrored) == {
        git.FETCHED_NAMESPACE + "alpha",
        git.FETCHED_NAMESPACE + "beta",
    }
    stamped, why = git.FETCHED.row(_store(work), "origin")
    assert why == "" and stamped is not None
    assert stamped.data["refs"] == 2
    assert stamped.data["series"] == ["alpha", "beta", "gamma"]
    # A ref origin dropped goes from the mirror on the next fetch.
    assert git.drop(_store(other), beta.ref) == ""
    assert git.fetch_store(_store(work), series=("alpha", "beta"))[:2] == (1, "")
    assert git.list_refs(_store(work), git.FETCHED_NAMESPACE) == {
        git.FETCHED_NAMESPACE + "alpha": mirrored[git.FETCHED_NAMESPACE + "alpha"]
    }
    # The mirror is never pushed and never written by hand.
    assert "workshop-origin" not in _git(work, "ls-remote", "origin")
    assert "writes only under" in git.put(
        _store(work), git.FETCHED_NAMESPACE + "alpha", {"r": "{}"}, message="no"
    )
    # An origin that cannot answer is the reason, and the last mirror stands.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    fetched = git.fetch_store(_store(work), series=("alpha",))
    assert fetched.held == 0 and fetched.why and fetched.changed == 0
    assert git.list_refs(_store(work), git.FETCHED_NAMESPACE) is not None


def test_fetch_store_brings_origins_branches_in_the_same_fetch_when_asked(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    alpha = git.Series("alpha", window=50, ci_only=False)
    assert alpha.put(_store(other), {"r": {"x": "alpha"}}, message="alpha") == ""
    _git(other, "checkout", "-b", "feat/9-theirs")
    (other / "theirs.txt").write_text("t\n")
    _git(other, "add", ".")
    _git(other, "commit", "-m", "feat: theirs")
    _git(other, "push", "-u", "origin", "feat/9-theirs")
    # The narrow fetch first: the store alone, no branch comes with it.
    assert git.fetch_store(_store(work), series=("alpha",))[:2] == (1, "")
    assert "origin/feat/9-theirs" not in _git(work, "branch", "-r")
    # Asked for the branches, one fetch brings the store and origin's
    # heads, and a branch origin dropped goes from the remote-tracking
    # refs the way a dropped ref goes from the mirror.
    with counting_spawns() as spawned:
        assert git.fetch_store(_store(work), series=("alpha",), branches=True)[:2] == (
            1,
            "",
        )
    assert spawned["git fetch"] == 1
    assert "origin/feat/9-theirs" in _git(work, "branch", "-r")
    assert git.list_refs(_store(work), git.FETCHED_NAMESPACE) is not None
    _git(other, "push", "origin", "--delete", "feat/9-theirs")
    assert git.fetch_store(_store(work), series=("alpha",), branches=True)[:2] == (
        1,
        "",
    )
    assert "origin/feat/9-theirs" not in _git(work, "branch", "-r")


def test_fetch_store_counts_what_moved_and_a_quiet_origin_moves_nothing(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    # A failed fetch first: nothing held, nothing changed, the reason.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    failed = git.fetch_store(_store(work), series=("alpha",))
    assert failed.held == 0 and failed.changed == 0 and failed.why
    _git(work, "remote", "set-url", "origin", str(tmp_path / "origin.git"))
    alpha = git.Series("alpha", window=50, ci_only=False)
    assert alpha.put(_store(other), {"r": {"x": "one"}}, message="one") == ""
    assert git.fetch_store(_store(work), series=("alpha",)) == git.Fetched(1, "", 1)
    # Quiet origin: the round trip is the whole cost and nothing moves.
    assert git.fetch_store(_store(work), series=("alpha",)) == git.Fetched(1, "", 0)
    # A moved ref and a pruned one each count once.
    assert alpha.put(_store(other), {"r": {"x": "two"}}, message="two") == ""
    assert git.fetch_store(_store(work), series=("alpha",)) == git.Fetched(1, "", 1)
    assert git.drop(_store(other), alpha.ref) == ""
    assert git.fetch_store(_store(work), series=("alpha",)) == git.Fetched(0, "", 1)


def test_the_fetched_snapshot_answers_from_the_mirror_and_never_reaches_origin(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    alpha = git.Series("alpha", window=50, ci_only=False)
    assert alpha.put(_store(other), {"r": {"x": "alpha"}}, message="alpha") == ""
    assert git.fetch_store(_store(work), series=("alpha", "beta"))[:2] == (1, "")
    # A ref written after the fetch is not in the mirror: the snapshot
    # is what the last sync saw, by design.
    beta = git.Series("beta", window=50, ci_only=False)
    assert beta.put(_store(other), {"r": {"x": "beta"}}, message="beta") == ""
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    local = git.Series("scratch", window=5, ci_only=False, local=True)
    with counting_spawns() as spawned, git.fetched_snapshot(_store(work)):
        assert [row.data["x"] for row in alpha.rows(_store(work)).rows] == ["alpha"]
        assert git.read(_store(work), beta.ref) == git.Read(None, None, failed=False)
        listed = git.list_refs(_store(work), alpha.ref)
        assert listed is not None and set(listed) == {alpha.ref}
        heads = git.list_refs(_store(work), "refs/heads/")
        assert heads is not None and set(heads) == {"refs/heads/main"}
        # A remote snapshot opened inside shares the mirror.
        with git.remote_snapshot(_store(work), fetch=("alpha", "beta")):
            assert not alpha.rows(_store(work)).failed
        # A remote series is refused; a local one writes as ever.
        why = alpha.put(_store(work), {"r": {"x": "changed"}}, message="no")
        assert "writes nothing to origin" in why
        assert local.put(_store(work), {"r": {"x": "local"}}, message="yes") == ""
        assert [row.data["x"] for row in local.rows(_store(work)).rows] == ["local"]
    assert spawned["git fetch"] == 0 and spawned["git ls-remote"] == 0
    assert spawned["git push"] == 0


def test_the_mirror_that_cannot_be_listed_and_a_stamp_that_is_not_a_row_are_reasons(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every fallback is a printed reason, never an absence."""
    _, work = repos
    named = ("metrics",)
    assert git.fetch_store(_store(work), series=named)[:2] == (0, "")
    # A stamp that is not a row of the schema: the reason names it.
    assert git.put(_store(work), git.FETCHED.ref, {"origin": "junk"}, message="x") == ""
    with git.fetched_snapshot(_store(work)):
        found = git.read(_store(work), REF)
    assert found.failed and "origin:" in found.reason
    # The stamp is a row again.
    assert git.fetch_store(_store(work), series=named)[:2] == (0, "")
    # git refusing the listing, on the fetch and under the snapshot.
    monkeypatch.setattr(store_module, "_local_refs", lambda root, prefix: None)
    assert git.fetch_store(_store(work), series=named)[:2] == (
        0,
        "the mirror could not be listed",
    )
    with git.fetched_snapshot(_store(work)):
        found = git.read(_store(work), REF)
    assert found.failed and found.reason.endswith("the mirror could not be listed")


def test_fetch_store_mirrors_named_prefixes_and_fetched_snapshot_scopes_them(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    other = _clone(tmp_path, "other", tmp_path / "origin.git")
    proved = git.Keyed("proved", ("base", "leg"), ci_only=False)
    assert (
        proved.series("main", "ubuntu").put(
            _store(other), {"a": {"ok": True}}, message="m"
        )
        == ""
    )
    assert (
        proved.series("main", "macos").put(
            _store(other), {"b": {"ok": True}}, message="m"
        )
        == ""
    )
    assert (
        proved.series("feat", "ubuntu").put(
            _store(other), {"c": {"ok": True}}, message="f"
        )
        == ""
    )
    metrics = git.Series("metrics", ci_only=False)
    assert metrics.put(_store(other), {"r1": {"ok": True}}, message="r") == ""

    fetched = git.fetch_store(
        _store(work), series=("metrics",), prefixes=("proved/main/",)
    )
    assert fetched.why == ""
    assert fetched.held == 3
    with git.fetched_snapshot(_store(work)):
        # Mirrored single series and mirrored family prefix both read offline.
        assert metrics.rows(_store(work)).rows[0].name == "r1"
        keys = proved.listed(_store(work), "main")
        assert keys == [("main", "macos"), ("main", "ubuntu")]
        assert proved.series("main", "ubuntu").rows(_store(work)).rows[0].name == "a"
        # Missing key inside the mirrored prefix reads as absence, not failure.
        missing = proved.series("main", "windows").rows(_store(work))
        assert not missing.failed and missing.rows == ()
        # Unmirrored branch key outside the prefix fails naming the scope.
        outside = proved.series("feat", "ubuntu").rows(_store(work))
        assert outside.failed and "proved/main/*" in outside.reason
        # Listing the whole unmirrored family returns None rather than partial keys.
        assert proved.listed(_store(work)) is None

    # A stale prefix stamp with non-list prefixes is ignored cleanly.
    assert (
        git.FETCHED.put(
            _store(work),
            {"origin": {"refs": 1, "series": ["metrics"], "prefixes": "bad"}},
            message="bad",
        )
        == ""
    )
    with git.fetched_snapshot(_store(work)):
        assert proved.series("main", "ubuntu").rows(_store(work)).failed
