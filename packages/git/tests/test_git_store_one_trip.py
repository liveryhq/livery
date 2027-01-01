"""A live read of a remote ref is one fetch, whatever the remote holds."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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
from livery.git.testing import counting_spawns

PLAN = git.NAMESPACE + "plan/"


def _refs_of_the_store(work: Path) -> str:
    """The refs a read or a write could have left in the checkout."""
    return _git(work, "for-each-ref", "refs/workshop*")


def test_absence_costs_one_fetch_and_leaves_nothing(repos: tuple[Path, Path]) -> None:
    _, work = repos
    with counting_spawns() as spawned:
        found = git.read(_store(work), PLAN + "53132950718")
    assert found == git.Read(None, None, failed=False)
    assert spawned["git fetch"] == 1 and spawned["git"] == 1, spawned
    assert _refs_of_the_store(work) == ""
    assert not (work / ".git" / "FETCH_HEAD").exists()


def test_the_first_write_of_a_ref_is_one_fetch_and_one_push(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    with counting_spawns() as spawned:
        assert git.put(_store(work), PLAN + "first", {"a": "1"}, message="m") == ""
    assert spawned["git fetch"] == 1 and spawned["git push"] == 1, spawned
    assert spawned["git"] == 2, spawned


def test_an_unreachable_remote_is_a_failure_in_git_s_words_after_one_fetch(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    _, work = repos
    _git(work, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    with counting_spawns() as spawned:
        found = git.read(_store(work), PLAN + "any")
    assert found.failed and found.files is None and found.sha is None
    assert "gone.git" in found.reason
    assert spawned["git"] == 1, spawned


def test_a_checkout_that_is_no_repository_is_a_failure(tmp_path: Path) -> None:
    found = git.read(_store(tmp_path), PLAN + "any")
    assert found.failed and found.reason != ""


@pytest.mark.parametrize("ref", ["1234", "abc/longer-name", "1", "ab"])
def test_a_pattern_has_one_star_and_matches_the_ref_it_is_for(ref: str) -> None:
    before, star, after = store_module._pattern_of(PLAN + ref).partition("*")
    assert star and "*" not in after
    assert before + after == PLAN + ref


def test_refs_the_pattern_also_matches_are_never_taken_for_the_one_asked(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    origin, work = repos
    # The pattern for "1234" or the one for "1" matches each of these as well.
    neighbours = ("12x34", "12/9/34", "x/1", "12/1")
    writer = _store(work)
    for name in neighbours:
        assert git.put(writer, PLAN + name, {"is": name}, message="m") == ""
    fresh = _clone(tmp_path, "fresh", origin)
    reader = _store(fresh)
    for name in ("1234", "1"):
        found = git.read(reader, PLAN + name)
        assert (found.files, found.failed) == (None, False), name
        assert _refs_of_the_store(fresh) == ""
    for name in ("1234", "1"):
        assert git.put(writer, PLAN + name, {"is": name}, message="m") == ""
    for name in ("1234", "1", *neighbours):
        assert read_files(reader, PLAN + name) == {"is": name}
        assert _refs_of_the_store(fresh) == ""


def test_reads_at_the_same_time_each_get_their_own_ref(
    repos: tuple[Path, Path],
) -> None:
    _, work = repos
    names = [f"same-time-{n}" for n in range(4)]
    ops = [git.RefPut(PLAN + name, {"is": name}, "m") for name in names]
    assert git.put_many(_store(work), ops) == ""
    with ThreadPoolExecutor(4) as pool:
        found = list(
            pool.map(lambda name: read_files(_store(work), PLAN + name), names)
        )
    assert found == [{"is": name} for name in names]
    assert _refs_of_the_store(work) == ""
