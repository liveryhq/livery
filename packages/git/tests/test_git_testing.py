"""One build in the process serves every test that asks for its repositories."""

from __future__ import annotations

from functools import partial
from pathlib import Path, PureWindowsPath

import pytest

from git_seeds import run_git
from livery.git import testing
from livery.git.testing import _seeds, seeded

_BUILT: list[str] = []


def _pair(base: Path, name: str = "work", *, files: int = 1) -> None:
    """A bare origin and a pushed clone called *name*, with *files* files."""
    _BUILT.append(name)
    run_git(base, "init", "-q", "--bare", "--initial-branch=main", "origin.git")
    run_git(base, "clone", "-q", str(base / "origin.git"), name)
    work = base / name
    for number in range(files):
        (work / f"{number}.txt").write_text("text\n")
    run_git(work, "add", ".")
    run_git(work, "commit", "-qm", "init")
    run_git(work, "push", "-q", "-u", "origin", "main")


def _with_a_worktree(base: Path) -> None:
    _pair(base)
    run_git(base / "work", "worktree", "add", "-q", "../linked")


def _fails_once(base: Path) -> None:
    (base / "half").write_text("half\n")
    _BUILT.append("tried")
    if _BUILT.count("tried") == 1:
        raise RuntimeError("the build failed")
    (base / "whole").write_text("whole\n")


@pytest.fixture(autouse=True)
def _no_seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_seeds, "_SEEDS", {})
    _BUILT.clear()


def test_the_public_names() -> None:
    assert testing.__all__ == ["counting_spawns", "seeded"]


def test_a_second_copy_runs_no_build_and_shares_nothing_with_the_first(
    tmp_path: Path,
) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    assert seeded(_pair, one) == one
    seeded(_pair, two)
    assert _BUILT == ["work"]
    (one / "work" / "0.txt").write_text("changed\n")
    run_git(one / "work", "commit", "-qam", "change")
    run_git(one / "work", "push", "-q")
    heads = [
        run_git(base / "origin.git", "rev-parse", "main").strip() for base in (one, two)
    ]
    assert heads[0] != heads[1]
    assert run_git(two / "work", "ls-remote", "origin", "main").split()[0] == heads[1]
    assert run_git(two / "work", "status", "--porcelain") == ""


def test_other_options_are_another_build(tmp_path: Path) -> None:
    seeded(_pair, tmp_path / "one", "left")
    seeded(_pair, tmp_path / "two", "left", files=2)
    seeded(_pair, tmp_path / "three", "left", files=2)
    assert _BUILT == ["left", "left"]
    copied = (tmp_path / "three" / "left").glob("*.txt")
    assert sorted(path.name for path in copied) == ["0.txt", "1.txt"]


def test_a_build_that_fails_leaves_nothing_for_the_next_call(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="the build failed"):
        seeded(_fails_once, tmp_path / "one")
    assert not (tmp_path / "one").exists()
    seeded(_fails_once, tmp_path / "two")
    assert (tmp_path / "two" / "whole").is_file()


def test_a_build_that_reads_variables_around_it_is_refused(tmp_path: Path) -> None:
    text = "outer"

    def build(base: Path) -> None:
        (base / text).write_text(text)

    with pytest.raises(ValueError, match="pass what it needs as options"):
        seeded(build, tmp_path)
    with pytest.raises(ValueError, match="pass what it needs as options"):
        seeded(lambda base: None, tmp_path)
    with pytest.raises(ValueError, match="pass what it needs as options"):
        seeded(partial(_pair, files=2), tmp_path)


def test_a_build_with_a_linked_worktree_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"linked worktree at .*linked"):
        seeded(_with_a_worktree, tmp_path)


def test_a_backslash_is_doubled_as_git_writes_it() -> None:
    path = PureWindowsPath("C:\\seed\\work")
    assert _seeds._escaped(path) == "C:\\\\seed\\\\work"


def test_every_process_is_counted_by_program_and_subcommand(tmp_path: Path) -> None:
    with testing.counting_spawns() as spawned:
        run_git(tmp_path, "-c", "init.defaultBranch=main", "init", "-q")
        run_git(tmp_path, "status", "--porcelain")
    run_git(tmp_path, "status")  # after the block, so not counted
    assert spawned["git"] == 2
    assert spawned["git init"] == spawned["git status"] == 1


def test_a_block_that_raises_stops_the_count(tmp_path: Path) -> None:
    with (
        pytest.raises(RuntimeError, match="stop"),
        testing.counting_spawns() as spawned,
    ):
        raise RuntimeError("stop")
    run_git(tmp_path, "init", "-q")
    assert spawned["git"] == 0
