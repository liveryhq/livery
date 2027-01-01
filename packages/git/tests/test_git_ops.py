"""Every function of livery.git against a real repository, failures first."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

import livery.tools as tools
from livery import git
from livery.git import _ops
from livery.git.testing import counting_spawns


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _identify(cwd: Path) -> None:
    with (cwd / ".git" / "config").open("a", encoding="utf-8") as cfg:
        cfg.write(
            "[user]\n\tname = tester\n\temail = tester@example.invalid\n"
            "[commit]\n\tgpgsign = false\n"
            "[tag]\n\tgpgsign = false\n"
        )


def _commit(cwd: Path, name: str, text: str, message: str) -> str:
    (cwd / name).write_text(text)
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "-q", "-m", message)
    return _git(cwd, "rev-parse", "HEAD").strip()


@pytest.fixture(scope="module")
def _repo_seed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One bare origin + pushed clone built once per module and copied per test."""
    base = tmp_path_factory.mktemp("git-ops-seed")
    origin = base / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare", "--initial-branch=main")
    clone = base / "clone"
    _git(base, "clone", "-q", str(origin), "clone")
    _identify(clone)
    _commit(clone, "seed.txt", "seed\n", "chore: seed")
    _git(clone, "push", "-q", "-u", "origin", "main")
    return base


@pytest.fixture
def repo(_repo_seed: Path, tmp_path: Path) -> tuple[Path, Path]:
    """A bare origin and a clone on main with one pushed commit."""
    dest = tmp_path / "rig"
    shutil.copytree(_repo_seed, dest)
    spellings = (
        (str(_repo_seed), str(dest)),
        (_repo_seed.as_posix(), dest.as_posix()),
        (
            str(_repo_seed).replace("\\", "\\\\"),
            str(dest).replace("\\", "\\\\"),
        ),
    )
    config = dest / "clone" / ".git" / "config"
    text = config.read_text("utf-8")
    for old, new in spellings:
        text = text.replace(old, new)
    config.write_text(text, "utf-8")
    return dest / "clone", dest / "origin.git"


def _second_clone(tmp_path: Path, origin: Path) -> Path:
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(origin), "other")
    _identify(other)
    return other


class _Failing:
    """A git handle whose every call exits *code* with *words*."""

    def __init__(self, code: int, words: str = "boom") -> None:
        self.code = code
        self.words = words

    def opts(self, **_: Any) -> _Failing:
        return self

    def __call__(self, *args: str) -> tools.Result:
        return tools.Result(code=self.code, stdout="", stderr=self.words)


# --- the door ----------------------------------------------------------------


def test_run_raises_with_gits_words_and_call_returns_the_code(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    with pytest.raises(git.GitError) as caught:
        git.run(clone, "rev-parse", "--verify", "nonesuch")
    assert "git rev-parse --verify nonesuch exited" in str(caught.value)
    assert "nonesuch" in str(caught.value)
    assert git.call(clone, "rev-parse", "--verify", "nonesuch").code != 0
    assert git.run(clone, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"


def test_a_secret_argument_reads_as_stars_in_the_error_and_reaches_git(
    repo: tuple[Path, Path],
) -> None:
    from livery.footman import Secret

    # The failure first: a token-carrying URL set on a remote that does
    # not exist fails, and the message names the call with *** where
    # the URL stands. On a remote that exists the URL is set as it is:
    # git receives the value.
    clone, _ = repo
    url = Secret("http://oauth2:s3cret@forge.example/acme/tools.git")
    with pytest.raises(git.GitError) as caught:
        git.set_remote_url(clone, "nonesuch", url)
    assert str(caught.value).startswith("git remote set-url nonesuch *** exited ")
    assert "s3cret" not in str(caught.value)
    git.set_remote_url(clone, "origin", url)
    assert git.remote_url(clone) == "http://oauth2:s3cret@forge.example/acme/tools.git"


def test_call_hands_each_argument_to_the_tool_as_the_object_it_is(
    repo: tuple[Path, Path],
) -> None:
    from livery.footman import Secret
    from livery.tools.testing import answers

    # A Secret that reaches the tool handle unchanged is shown as ***;
    # one turned into a plain str on the way would be shown in the clear.
    clone, _ = repo
    url = Secret("http://oauth2:s3cret@forge.example/acme/tools.git")
    with answers() as calls:
        git.call(clone, "push", "-q", url, "main")
    assert calls[0].args[2] is url
    assert calls[0].command == "git push -q *** main"


def test_call_and_run_forward_an_explicit_environment(
    repo: tuple[Path, Path],
) -> None:
    import os

    clone, _ = repo
    custom = {**os.environ, "GIT_AUTHOR_EMAIL": "env-test@example.com"}
    out = git.run(clone, "var", "GIT_AUTHOR_IDENT", env=custom)
    assert "<env-test@example.com>" in out


# --- failures the real git cannot stage, forced through a failing handle ------


def test_a_remote_probe_starts_no_git_and_raises_outside_a_repository(
    repo: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(tools, "git", _Failing(128, "fatal: broken"))
    with pytest.raises(git.GitError, match="outside"):
        git.has_remote(outside)
    assert git.has_remote(clone)
    assert not git.has_remote(clone, "nonesuch")


def test_a_conflict_probe_raises_on_any_failure_but_a_conflict(
    repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    assert not git.conflicts_with_base(clone, "main")
    monkeypatch.setattr(tools, "git", _Failing(128, "fatal: broken"))
    with pytest.raises(git.GitError, match="merge-tree exited 128"):
        git.conflicts_with_base(clone, "main")


def test_a_local_branch_probe_raises_on_any_failure_but_absence(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, _ = repo
    assert git.local_branch_exists(clone, "main")
    assert not git.local_branch_exists(clone, "nonesuch")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with pytest.raises(git.GitError, match="is not a git repository"):
        git.local_branch_exists(elsewhere, "main")


def test_an_object_the_checkout_lacks_raises_naming_it(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    with pytest.raises(git.GitError, match=f"{'f' * 40} is not in the repository"):
        git.tree_diff(clone, "f" * 40, git.head_sha(clone))
    with pytest.raises(git.GitError, match="exited 128"):
        git.commit_message(clone, "f" * 40)


def test_a_rev_parse_answer_that_is_no_sha_is_a_failure(
    repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    monkeypatch.setattr(_ops, "run", lambda *_: "")
    with pytest.raises(git.GitError, match="named no object"):
        git.commit_message(clone, "main@{1}")


def test_the_working_tree_id_raises_when_the_scratch_index_cannot_be_written(
    repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    real = tools.git

    class _AddFails:
        def opts(self, **kw: Any) -> Any:
            if "env" in kw:
                return _Failing(1, "index locked")
            return real.opts(**kw)

    monkeypatch.setattr(tools, "git", _AddFails())
    with pytest.raises(git.GitError, match="index locked"):
        git.working_tree_id(clone)


def test_remote_listings_answer_empty_on_output_git_never_gives(
    repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    monkeypatch.setattr(_ops, "run", lambda *_: "")
    assert git.remote_tags(clone) == ()
    assert git.remote_branches(clone, "x/") == ()
    # A listing line naming no ref is passed over.
    monkeypatch.setattr(_ops, "run", lambda *_: "abc\tHEAD\n\t\n")
    assert git.remote_tags(clone) == ()
    assert git.remote_branches(clone, "x/") == ()


# --- where the checkout stands ----------------------------------------------


def test_the_position_is_one_process_and_detached_has_no_branch(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    with counting_spawns() as spawned:
        branch, head = git.position(clone)
    assert spawned["git"] == 0
    assert (branch, head) == (git.current_branch(clone), git.head_sha(clone))
    assert branch == "main" and len(head) == 40
    git.detach(clone, "HEAD")
    assert git.position(clone) == ("", head)
    assert git.current_branch(clone) == ""
    git.switch(clone, "main")
    assert git.current_branch(clone) == "main"


def test_has_commits_is_false_before_the_first_commit(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    _git(empty, "init", "-q", "--initial-branch=main")
    assert not git.has_commits(empty)
    assert not git.tags(empty)
    assert git.unpushed(empty) == []
    assert git.sha_of(empty, "HEAD") == ""
    with pytest.raises(git.GitError, match="HEAD names no commit"):
        git.head_sha(empty)
    _identify(empty)
    _commit(empty, "a.txt", "a\n", "chore: first")
    assert git.has_commits(empty)


def test_the_main_checkout_is_the_same_from_a_worktree(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, _ = repo
    tree = tmp_path / "tree"
    _git(clone, "worktree", "add", "-q", str(tree), "-b", "feat/1-tree")
    assert git.main_checkout(tree).resolve() == clone.resolve()
    assert git.main_checkout(clone).resolve() == clone.resolve()


def test_the_head_message_subject_and_body_agree(repo: tuple[Path, Path]) -> None:
    clone, _ = repo
    _commit(clone, "b.txt", "b\n", "feat: subject\n\nthe body\nsecond line")
    assert git.head_subject(clone) == "feat: subject"
    assert git.head_body(clone) == "the body\nsecond line"
    assert git.head_message(clone) == ("feat: subject", "the body\nsecond line")
    assert git.commit_message(clone, "HEAD").strip() == (
        "feat: subject\n\nthe body\nsecond line"
    )


def test_a_commit_s_time_is_git_s_own_and_an_unknown_name_refuses(
    repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-03-04T05:06:07+05:30")
    _commit(clone, "b.txt", "b\n", "feat: dated")
    with counting_spawns() as spawned:
        when = git.commit_time(clone)
        assert git.commit_time(clone, git.head_sha(clone)) == when
    assert when.isoformat() == "2026-03-04T05:06:07+05:30"
    assert spawned["git"] == 0, spawned
    with pytest.raises(git.GitError):
        git.commit_time(clone, "nowhere")


# --- objects and trees ------------------------------------------------------


def test_object_ids_read_a_file_a_directory_and_tolerate_an_absent_path(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    (clone / "pkg").mkdir()
    _commit(clone, "pkg/x.txt", "x\n", "feat: pkg")
    assert git.object_ids(clone, "HEAD", []) == {}
    found = git.object_ids(clone, "HEAD", ["seed.txt", "pkg", "nonesuch"])
    assert set(found) == {"seed.txt", "pkg"}
    assert found["pkg"] == git.object_id(clone, "HEAD:pkg")
    with pytest.raises(git.GitError):
        git.object_id(clone, "HEAD:nonesuch")


def test_the_working_tree_id_is_heads_when_clean_and_moves_with_untracked_files(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    head_tree = git.object_id(clone, "HEAD^{tree}")
    assert git.working_tree_id(clone) == head_tree
    (clone / ".gitignore").write_text("ignored.txt\n")
    _git(clone, "add", ".gitignore")
    _git(clone, "commit", "-q", "-m", "chore: ignore")
    clean = git.working_tree_id(clone)
    (clone / "ignored.txt").write_text("x\n")
    assert git.working_tree_id(clone) == clean
    (clone / "new.txt").write_text("new\n")
    dirty = git.working_tree_id(clone)
    assert dirty != clean
    assert git.is_clean(clone) is False
    assert git.dirty_paths(clone) == ["new.txt"]
    # The real index was never touched: nothing is staged.
    assert _git(clone, "diff", "--cached", "--name-only").strip() == ""
    # A repository without an index file yet reads the same way.
    fresh = clone.parent / "fresh"
    fresh.mkdir()
    _git(fresh, "init", "-q", "--initial-branch=main")
    (fresh / "a.txt").write_text("a\n")
    assert len(git.working_tree_id(fresh)) == 40


def test_tree_diffs_and_first_parent_trees(repo: tuple[Path, Path]) -> None:
    clone, _ = repo
    first = git.object_id(clone, "HEAD^{tree}")
    _commit(clone, "b.txt", "b\n", "feat: b")
    second = git.object_id(clone, "HEAD^{tree}")
    assert git.tree_diff(clone, first, second) == ["b.txt"]
    assert git.first_parent_trees(clone, 5) == [second, first]
    assert git.changed_between(clone, "HEAD~1", "HEAD", ("*.txt",)) == ["b.txt"]
    assert git.changed_between(clone, "HEAD~1", "HEAD", ("*.md",)) == []
    assert git.files_in_commit(clone, "HEAD") == ["b.txt"]
    assert git.file_at(clone, "HEAD", "b.txt") == "b\n"
    assert git.file_at(clone, "HEAD", "nonesuch") == ""
    assert git.file_at(clone, "HEAD", "") == ""  # the tree itself is no file
    assert git.last_commit_touching(clone, "b.txt") == git.head_sha(clone)
    assert git.last_commit_touching(clone, "nonesuch") == ""
    assert git.log_paths(clone, "HEAD~1..HEAD", ("b.txt",)) == ("feat: b",)
    assert git.recent_commits(clone, 1) == ((git.head_sha(clone), "feat: b"),)
    assert git.commits_since(clone, "HEAD~1") == 1


def test_blob_at_answers_empty_for_what_is_no_blob_of_the_store(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, _ = repo
    assert git.blob_at(clone, "") == ""
    assert git.blob_at(clone, "nonesuch") == ""
    assert git.blob_at(clone, "0" * 40) == ""
    # An id the store holds that names no blob: a commit, a tree.
    assert git.blob_at(clone, git.head_sha(clone)) == ""
    assert git.blob_at(clone, git.object_id(clone, "HEAD^{tree}")) == ""
    # A full id alone is read: an abbreviation names nothing here.
    assert git.blob_at(clone, git.object_id(clone, "HEAD:seed.txt")[:12]) == ""
    with pytest.raises(git.GitError, match="not a git repository"):
        git.blob_at(tmp_path / "nowhere", "0" * 40)


def test_blob_at_reads_a_blob_by_its_id_after_a_change_replaced_it(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    seed = git.object_id(clone, "HEAD:seed.txt")
    assert git.blob_at(clone, seed) == "seed\n"
    _commit(clone, "seed.txt", "changed\n", "feat: change")
    assert git.file_at(clone, "HEAD", "seed.txt") == "changed\n"
    # No tree names the old content any more; the store still holds it.
    assert git.blob_at(clone, seed) == "seed\n"


def test_blobs_at_reads_many_blobs_and_maps_invalid_or_missing_to_empty(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, _ = repo
    seed = git.object_id(clone, "HEAD:seed.txt")
    _commit(clone, "seed.txt", "changed\n", "feat: change")
    changed = git.object_id(clone, "HEAD:seed.txt")
    head = git.head_sha(clone)
    tree = git.object_id(clone, "HEAD^{tree}")
    missing = "0" * 40

    assert git.blobs_at(clone, ()) == {}
    assert git.blobs_at(clone, ("", "nonesuch", seed[:12])) == {
        "": "",
        "nonesuch": "",
        seed[:12]: "",
    }
    assert git.blobs_at(clone, (seed, changed, seed, missing, head, tree, "bad")) == {
        seed: "seed\n",
        changed: "changed\n",
        missing: "",
        head: "",
        tree: "",
        "bad": "",
    }
    with pytest.raises(git.GitError, match="not a git repository"):
        git.blobs_at(tmp_path / "nowhere", (missing,))


def test_sha_of_resolves_names_and_answers_empty_for_nothing(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    head = git.head_sha(clone)
    assert git.sha_of(clone, "main") == head
    assert git.sha_of(clone, "HEAD") == head
    assert git.sha_of(clone, "nonesuch") == ""
    # The grammar's corners: a peel, an abbreviation, a reflog spelling.
    assert git.sha_of(clone, "HEAD^{commit}") == head
    assert git.sha_of(clone, head[:7]) == head
    assert git.sha_of(clone, "main@{0}") == head
    assert git.sha_of(clone, "0000000") == ""
    assert git.sha_of(clone, "HEAD~99") == ""
    assert git.sha_of(clone, "HEAD~x") == ""
    assert git.sha_of(clone, "~1") == ""
    assert git.sha_of(clone, git.object_id(clone, "HEAD^{tree}")) == ""
    assert git.object_ids(clone, "main@{0}", ["seed.txt"]) == git.object_ids(
        clone, "HEAD", ["seed.txt"]
    )
    with pytest.raises(git.GitError, match="names nothing"):
        git.object_id(clone, "nonesuch")


# --- the remote ---------------------------------------------------------------


def test_a_fetch_brings_a_colleagues_push_and_tags_need_the_tag_fetch(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, origin = repo
    other = _second_clone(tmp_path, origin)
    pushed = _commit(other, "o.txt", "o\n", "feat: other")
    _git(other, "push", "-q", "origin", "main")
    _git(other, "tag", "-a", "pkg/v1.0.0", "-m", "pkg/v1.0.0", "HEAD~1")
    _git(other, "push", "-q", "origin", "pkg/v1.0.0")
    assert git.remote_head(clone, "main") != pushed
    git.fetch(clone)
    assert git.remote_head(clone, "main") == pushed
    assert git.remote_head(clone, "nonesuch") == ""
    assert git.behind_base(clone, "main") == 1
    assert git.subjects_ahead(clone, "main") == []
    assert git.is_ancestor(clone, "HEAD", pushed)
    assert not git.is_ancestor(clone, pushed, "HEAD")
    assert not git.is_ancestor(clone, "0" * 40, "HEAD")
    assert git.holds_commit(clone, pushed)
    tree = git.object_id(clone, "HEAD^{tree}")
    for named in ("0" * 40, pushed[:12], "main", "", tree):
        assert not git.holds_commit(clone, named)
    with pytest.raises(git.GitError, match="not a git repository"):
        git.holds_commit(tmp_path, pushed)
    git.fetch_tags(clone)
    assert git.tags(clone) == ("pkg/v1.0.0",)
    assert git.remote_tags(clone) == ("pkg/v1.0.0",)


def test_a_push_sets_upstream_and_a_leased_force_push_refuses_a_moved_origin(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, origin = repo
    git.create_branch(clone, "feat/1-work")
    _commit(clone, "w.txt", "w\n", "feat: work")
    git.push(clone, "feat/1-work")
    assert git.any_head(clone, "feat/1-work") == git.head_sha(clone)
    assert git.remote_branches(clone, "feat/") == ("feat/1-work",)
    assert git.tracking_branches(clone, "feat/") == ("feat/1-work",)
    assert git.local_branches(clone, "feat/") == ("feat/1-work",)
    # A symbolic ref pointing at a branch that is gone lists nothing.
    _git(clone, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/gone")
    assert git.tracking_branches(clone, "") == ("feat/1-work", "main")
    other = _second_clone(tmp_path, origin)
    _git(other, "switch", "-q", "feat/1-work")
    _commit(other, "o.txt", "o\n", "feat: moved")
    _git(other, "push", "-q", "origin", "feat/1-work")
    git.amend_all(clone)
    with pytest.raises(git.GitError, match="force-with-lease"):
        git.push_force(clone, "feat/1-work")
    git.fetch(clone)
    git.push_force(clone, "feat/1-work")
    assert git.remote_head(clone, "feat/1-work") == git.head_sha(clone)


def test_any_head_falls_back_to_the_remote_and_then_to_nothing(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, origin = repo
    other = _second_clone(tmp_path, origin)
    _git(other, "switch", "-q", "-c", "feat/2-remote")
    pushed = _commit(other, "r.txt", "r\n", "feat: remote only")
    _git(other, "push", "-q", "-u", "origin", "feat/2-remote")
    assert git.any_head(clone, "feat/2-remote") == pushed
    assert git.any_head(clone, "feat/3-nowhere") == ""


# --- merging and conflicts ----------------------------------------------------


def _conflicting_branches(clone: Path) -> None:
    git.create_branch(clone, "feat/1-ours")
    _commit(clone, "same.txt", "ours\n", "feat: ours")
    git.switch(clone, "main")
    _commit(clone, "same.txt", "theirs\n", "feat: theirs")
    _git(clone, "push", "-q", "origin", "main")
    git.switch(clone, "feat/1-ours")


def test_a_conflict_is_listed_with_each_sides_text_and_resolved_by_add(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    _conflicting_branches(clone)
    assert git.conflicts_with_base(clone, "main")
    with pytest.raises(git.GitError, match=r"merge-tree|CONFLICT|conflict"):
        git.merge_tree(clone, "main", "feat/1-ours")
    with pytest.raises(git.GitError):
        git.integrate(clone, "main")
    assert git.unmerged_paths(clone) == ["same.txt"]
    assert git.staged_text(clone, "same.txt", 1) == ""
    assert git.staged_text(clone, "same.txt", 2) == "ours\n"
    assert git.staged_text(clone, "same.txt", 3) == "theirs\n"
    assert git.staged_texts(clone, ["same.txt", "gone.txt"]) == {
        "same.txt": (None, "ours\n", "theirs\n"),
        "gone.txt": (None, None, None),
    }
    (clone / "same.txt").write_text("both\n")
    git.add(clone, "same.txt")
    assert git.unmerged_paths(clone) == []
    _git(clone, "-c", "core.editor=true", "commit", "-q", "--no-edit")
    assert git.merge_parents(clone) is not None


def test_staging_takes_one_git_however_many_paths(repo: tuple[Path, Path]) -> None:
    clone, _ = repo
    (clone / "gone.txt").write_text("gone\n")
    _git(clone, "add", "gone.txt")
    _git(clone, "commit", "-q", "-m", "a file to remove")
    (clone / "gone.txt").unlink()
    (clone / "new.txt").write_text("new\n")
    with counting_spawns() as spawned:
        git.add(clone)
        assert not spawned
        git.add(clone, "gone.txt", "new.txt")
    assert spawned["git"] == 1
    staged = _git(clone, "diff", "--cached", "--name-status").split()
    assert staged == ["D", "gone.txt", "A", "new.txt"]


def test_a_clean_merge_tree_writes_a_tree_and_integrate_merges(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    git.create_branch(clone, "feat/1-clean")
    _commit(clone, "mine.txt", "mine\n", "feat: mine")
    git.switch(clone, "main")
    _commit(clone, "theirs.txt", "theirs\n", "feat: theirs")
    _git(clone, "push", "-q", "origin", "main")
    git.switch(clone, "feat/1-clean")
    merged = git.merge_tree(clone, "main", "feat/1-clean")
    assert len(merged) == 40
    assert git.merge_parents(clone) is None
    git.integrate(clone, "main")
    parents = git.merge_parents(clone)
    assert parents is not None
    assert parents[0] == git.sha_of(clone, "HEAD~1")
    base = git.merge_base(clone, "main")
    assert base == git.remote_head(clone, "main")


def test_the_merge_base_raises_without_shared_history(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    _git(clone, "checkout", "-q", "--orphan", "orphan")
    _git(clone, "rm", "-rfq", ".")
    _commit(clone, "alone.txt", "alone\n", "chore: orphan")
    with pytest.raises(git.GitError):
        git.merge_base(clone, "main")


def test_commit_tree_and_merge_tree_never_modify_working_tree_or_index(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    base_sha = git.head_sha(clone)

    # Create two disjoint feature branches and one conflicting branch from base_sha.
    git.create_branch(clone, "feat/a")
    _commit(clone, "a.txt", "alpha\n", "feat: alpha")
    a_sha = git.head_sha(clone)

    git.switch(clone, "main")
    git.create_branch(clone, "feat/b")
    _commit(clone, "b.txt", "beta\n", "feat: beta")
    b_sha = git.head_sha(clone)

    git.switch(clone, "main")
    git.create_branch(clone, "feat/conflict")
    _commit(clone, "a.txt", "conflicting\n", "feat: conflict")
    conflict_sha = git.head_sha(clone)

    # Return to main and introduce both a staged change and an untracked file so
    # any accidental working-tree or index touch is caught immediately.
    git.switch(clone, "main")
    (clone / "staged.txt").write_text("staged-content\n", encoding="utf-8")
    git.add(clone, "staged.txt")
    (clone / "untracked.txt").write_text("untracked-content\n", encoding="utf-8")
    status_before = _git(clone, "status", "--porcelain")
    index_before = (clone / ".git" / "index").read_bytes()
    head_before = git.head_sha(clone)

    # Refusals FIRST: conflicting merge_tree (with explicit merge_base) and
    # invalid tree for commit_tree must raise GitError without touching anything.
    with pytest.raises(git.GitError):
        git.merge_tree(clone, a_sha, conflict_sha, merge_base=base_sha)
    with pytest.raises(git.GitError):
        git.commit_tree(
            clone,
            "0" * 40,
            parents=(base_sha,),
            message="bad tree",
        )
    assert _git(clone, "status", "--porcelain") == status_before
    assert (clone / ".git" / "index").read_bytes() == index_before
    assert git.head_sha(clone) == head_before

    # Synthesize batch tip: main + feat/a -> commit M1, then M1 + feat/b using
    # explicit merge_base=base_sha -> commit M2, all purely in .git/objects.
    t1 = git.merge_tree(clone, base_sha, a_sha, merge_base=base_sha)
    m1 = git.commit_tree(
        clone,
        t1,
        parents=(base_sha,),
        message="feat: alpha\n\nBody line with ^ and %s\n",
        author=("Alice Dev", "alice@example.invalid"),
        committer=("Queue Bot", "bot@example.invalid"),
    )
    t2 = git.merge_tree(clone, m1, b_sha, merge_base=base_sha)
    m2 = git.commit_tree(
        clone,
        t2,
        parents=(m1,),
        message="feat: beta",
        author=("Bob Dev", "bob@example.invalid"),
        committer=("Queue Bot", "bot@example.invalid"),
    )

    # Verify synthesized objects exist and carry the exact trees, parents,
    # identities, and messages.
    assert len(m1) == 40 and len(m2) == 40
    assert git.file_at(clone, m2, "a.txt") == "alpha\n"
    assert git.file_at(clone, m2, "b.txt") == "beta\n"
    assert git.commit_message(clone, m1).startswith("feat: alpha\n\nBody line")
    assert _git(clone, "rev-parse", f"{m2}~1").strip() == m1
    assert _git(clone, "rev-parse", f"{m1}~1").strip() == base_sha
    assert _git(clone, "show", "-s", "--format=%an <%ae>", m1).strip() == (
        "Alice Dev <alice@example.invalid>"
    )
    assert _git(clone, "show", "-s", "--format=%cn <%ce>", m1).strip() == (
        "Queue Bot <bot@example.invalid>"
    )

    # Working tree, index, and HEAD must be 100% untouched!
    assert _git(clone, "status", "--porcelain") == status_before
    assert (clone / ".git" / "index").read_bytes() == index_before
    assert git.head_sha(clone) == head_before
    assert not (clone / "a.txt").exists()
    assert not (clone / "b.txt").exists()


def test_changed_paths_count_commits_renames_and_untracked_files(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    git.create_branch(clone, "feat/1-paths")
    _commit(clone, "a.txt", "a\n", "feat: a")
    _git(clone, "mv", "a.txt", "b.txt")
    (clone / "pkg").mkdir()
    (clone / "pkg" / "deep.txt").write_text("deep\n")
    assert git.changed_paths(clone, "main") == ["a.txt", "b.txt", "pkg/deep.txt"]


# --- branches and config ----------------------------------------------------


def test_branches_are_created_switched_and_deleted(repo: tuple[Path, Path]) -> None:
    clone, _ = repo
    git.create_branch(clone, "feat/1-gone")
    assert git.current_branch(clone) == "feat/1-gone"
    git.switch(clone, "main")
    git.delete_branch(clone, "feat/1-gone")
    assert not git.local_branch_exists(clone, "feat/1-gone")
    git.commit_all(clone, "chore: nothing staged yet") if False else None
    (clone / "c.txt").write_text("c\n")
    git.commit_all(clone, "feat: c")
    assert git.head_subject(clone) == "feat: c"


def test_config_reads_writes_lists_and_unsets(repo: tuple[Path, Path]) -> None:
    clone, _ = repo
    assert git.config_get(clone, "branch.main.workshop-parent") == ""
    assert git.config_get(clone, "nodot") == ""
    assert git.config_get(clone.parent, "user.name") == ""  # no repository there
    git.config_set(clone, "branch.main.workshop-parent", "feat/0")
    git.config_set(clone, "branch.main.workshop-parent-tip", "abc")
    assert git.config_get(clone, "branch.main.workshop-parent") == "feat/0"
    assert git.config_regexp(clone, r"^branch\.main\.workshop-parent") == {
        "branch.main.workshop-parent": "feat/0",
        "branch.main.workshop-parent-tip": "abc",
    }
    assert git.config_regexp(clone, r"^nonesuch\.") == {}
    git.config_unset(clone, "branch.main.workshop-parent")
    git.config_unset(clone, "branch.main.workshop-parent")  # already gone
    assert git.config_get(clone, "branch.main.workshop-parent") == ""


def test_the_author_email_is_what_git_resolves_environment_first(
    repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    assert git.author_email(clone) == "tester@example.invalid"
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "rider@example.invalid")
    assert git.author_email(clone) == "rider@example.invalid"


# --- the functions the workshop's direct calls converged on ---------------------


def test_fetch_prunes_forces_and_takes_a_tag(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, origin = repo
    other = _second_clone(tmp_path, origin)
    _git(other, "switch", "-q", "-c", "feat/9-gone")
    _commit(other, "g.txt", "g\n", "feat: gone")
    _git(other, "push", "-q", "-u", "origin", "feat/9-gone")
    _git(other, "tag", "-a", "v1", "-m", "v1")
    _git(other, "push", "-q", "origin", "v1")
    git.fetch(clone, prune=True)
    assert "feat/9-gone" in git.tracking_branches(clone, "feat/")
    _git(other, "push", "-q", "origin", "--delete", "feat/9-gone")
    git.fetch(clone, prune=True)
    assert "feat/9-gone" not in git.tracking_branches(clone, "feat/")
    git.fetch_tag(clone, "v1")
    assert "v1" in git.tags(clone)
    # The tag recut elsewhere replaces the one held here under force.
    _git(other, "tag", "-f", "-a", "v1", "-m", "v1 again", "HEAD~1")
    _git(other, "push", "-q", "-f", "origin", "v1")
    git.fetch_tag(clone, "v1")
    assert git.sha_of(clone, "v1") == git.sha_of(clone, "HEAD")
    git.fetch(clone, "main", force=True)


def test_a_branch_is_recreated_reset_and_the_tree_cleaned(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    head = git.head_sha(clone)
    git.switch_new(clone, "chore/x")
    _commit(clone, "x.txt", "x\n", "chore: x")
    git.switch_new(clone, "chore/x", head)
    assert git.head_sha(clone) == head
    _commit(clone, "y.txt", "y\n", "chore: y")
    git.reset_hard(clone, head)
    assert not (clone / "y.txt").exists()
    (clone / "loose.txt").write_text("l\n")
    (clone / "kept.txt").write_text("k\n")
    assert git.clean(clone, keep=["kept.txt"], dry_run=True) == ["loose.txt"]
    assert (clone / "loose.txt").exists()
    assert git.clean(clone, keep=["kept.txt"]) == ["loose.txt"]
    assert not (clone / "loose.txt").exists() and (clone / "kept.txt").exists()
    assert git.clean(clone) == ["kept.txt"]


def test_lines_of_a_span_and_the_unpushed_commits(repo: tuple[Path, Path]) -> None:
    clone, _ = repo
    assert git.unpushed(clone) == []
    _commit(clone, "u.txt", "u\n", "feat: unpushed")
    assert [line.split(" ", 1)[1] for line in git.unpushed(clone)] == ["feat: unpushed"]
    assert [
        line.split(" ", 1)[1] for line in git.oneline(clone, "origin/main..main")
    ] == ["feat: unpushed"]
    assert git.oneline(clone, "main..origin/main") == []


def test_ls_remote_reads_heads_tags_and_a_url(repo: tuple[Path, Path]) -> None:
    clone, origin = repo
    _git(clone, "tag", "-a", "pkg/v1.0.0", "-m", "pkg/v1.0.0")
    _git(clone, "push", "-q", "origin", "pkg/v1.0.0")
    head = git.head_sha(clone)
    assert git.ls_remote(clone, "refs/heads/main") == {"refs/heads/main": head}
    # An annotated tag lists as its own object; the peeled entry is left out.
    assert git.ls_remote(clone, tags=True) == {
        "refs/tags/pkg/v1.0.0": git.object_id(clone, "pkg/v1.0.0")
    }
    assert git.ls_remote(clone, "refs/heads/main", remote=str(origin)) == {
        "refs/heads/main": head
    }
    assert git.ls_remote(clone, "refs/heads/nonesuch") == {}


def test_a_push_names_its_remote_forces_and_a_refspec_pushes_or_deletes_a_tag(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, origin = repo
    other = _second_clone(tmp_path, origin)
    _commit(other, "o.txt", "o\n", "feat: other")
    _git(other, "push", "-q", "origin", "main")
    _commit(clone, "c.txt", "c\n", "feat: mine")
    with pytest.raises(git.GitError):
        git.push(clone, "main")
    git.push(clone, "main", remote="origin", force=True)
    assert git.ls_remote(clone, "refs/heads/main")["refs/heads/main"] == git.head_sha(
        clone
    )
    _git(clone, "tag", "-a", "t1", "-m", "t1")
    git.push_refspec(clone, "refs/tags/t1")
    assert "refs/tags/t1" in git.ls_remote(clone, tags=True)
    git.push_refspec(clone, ":refs/tags/t1")
    assert "refs/tags/t1" not in git.ls_remote(clone, tags=True)


def test_a_worktree_is_added_detached_and_removed(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, _ = repo
    tree = tmp_path / "tree"
    git.worktree_add(clone, tree, "main", detach=True)
    assert (tree / "seed.txt").is_file() and git.current_branch(tree) == ""
    git.worktree_remove(clone, tree)
    assert not tree.exists()
    _git(clone, "branch", "feat/wt")
    git.worktree_add(clone, tree, "feat/wt")
    assert git.current_branch(tree) == "feat/wt"
    git.worktree_remove(clone, tree)
    with pytest.raises(git.GitError):
        git.worktree_add(clone, tree, "main")  # main is checked out here already


def test_restore_tracks_and_unstage(repo: tuple[Path, Path]) -> None:
    clone, _ = repo
    (clone / "seed.txt").write_text("changed\n")
    assert git.restore(clone, "seed.txt") == ""
    assert (clone / "seed.txt").read_text() == "seed\n"
    assert "nonesuch" in git.restore(clone, "nonesuch")
    assert git.tracks(clone, "HEAD:seed.txt")
    assert not git.tracks(clone, "HEAD:nonesuch")
    assert not git.tracks(clone, "nonesuch:seed.txt")
    assert git.file_at(clone, "nonesuch", "seed.txt") == ""
    (clone / "new.txt").write_text("n\n")
    _git(clone, "add", "new.txt")
    git.unstage(clone, "new.txt")
    git.unstage(clone, "never-added.txt")
    assert git.dirty_paths(clone) == ["new.txt"]
    assert "new.txt" in _git(clone, "status", "--porcelain")


def test_ls_files_lists_the_index_the_others_and_a_path(
    repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    (clone / "pkg").mkdir()
    (clone / "pkg" / "a.txt").write_text("a\n")
    (clone / ".gitignore").write_text("ignored.txt\n")
    (clone / "ignored.txt").write_text("i\n")
    assert git.ls_files(clone) == ["seed.txt"]
    assert git.ls_files(clone, others=True) == [".gitignore", "pkg/a.txt", "seed.txt"]
    assert git.ls_files(clone, "pkg", others=True, cached=False) == ["pkg/a.txt"]
    monkeypatch.setattr(tools, "git", _Failing(128, "fatal: not a git repository"))
    with pytest.raises(git.GitError, match="not a git repository"):
        git.ls_files(clone)


def test_remotes_are_read_added_and_repointed(
    repo: tuple[Path, Path], tmp_path: Path
) -> None:
    clone, origin = repo
    assert git.remote_url(clone) == str(origin)
    assert git.remotes(clone) == ("origin",)
    with pytest.raises(git.GitError):
        git.remote_url(clone, "nonesuch")
    git.add_remote(clone, "mirror", str(tmp_path / "mirror.git"))
    git.set_remote_url(clone, "mirror", str(tmp_path / "elsewhere.git"))
    assert git.remote_url(clone, "mirror") == str(tmp_path / "elsewhere.git")
    assert git.remotes(clone) == ("mirror", "origin")


def test_tag_dates_pair_each_tag_with_its_day(repo: tuple[Path, Path]) -> None:
    clone, _ = repo
    _git(clone, "tag", "-a", "packages/x/v0.1.0", "-m", "x")
    _git(clone, "tag", "packages/y/v0.2.0")
    _git(clone, "tag", "packagesx/v0.3.0")
    dated = dict(git.tag_dates(clone, "refs/tags/packages"))
    assert set(dated) == {"packages/x/v0.1.0", "packages/y/v0.2.0"}
    assert all(len(day) == 10 for day in dated.values())
    assert git.tag_dates(clone, "refs/tags/nonesuch") == []
    assert [tag for tag, _ in git.tag_dates(clone, "refs/tags/")] == [
        "packages/x/v0.1.0",
        "packages/y/v0.2.0",
        "packagesx/v0.3.0",
    ]


def test_behind_and_conflicts_accept_an_explicit_head_ref(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    _git(clone, "checkout", "-b", "feat/other")
    (clone / "shared.txt").write_text("branch\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "feat: branch change")
    branch_sha = git.head_sha(clone)
    _git(clone, "checkout", "main")
    (clone / "shared.txt").write_text("main\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "chore: main change")
    _git(clone, "push", "origin", "main")
    assert git.behind_base(clone, "main") == 0
    assert git.behind_base(clone, "main", head=branch_sha) == 1
    assert not git.conflicts_with_base(clone, "main")
    assert git.conflicts_with_base(clone, "main", head=branch_sha)


def test_tree_entries_reads_direct_children_and_omits_missing_or_blobs(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    (clone / "pkg" / "src").mkdir(parents=True)
    (clone / "pkg" / "tests").mkdir(parents=True)
    (clone / "pkg" / "src" / "mod.py").write_text("x = 1\n")
    (clone / "pkg" / "tests" / "test_mod.py").write_text("assert True\n")
    (clone / "pkg" / "pyproject.toml").write_text("[project]\nname = 'p'\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "feat: add pkg tree")

    assert git.tree_entries(clone, "HEAD", ()) == {}
    entries = git.tree_entries(clone, "HEAD", ("pkg", "seed.txt", "does/not/exist"))
    assert set(entries) == {"pkg"}
    assert set(entries["pkg"]) == {"src", "tests", "pyproject.toml"}
    ids = git.object_ids(clone, "HEAD", ("pkg/src", "pkg/tests", "pkg/pyproject.toml"))
    assert entries["pkg"]["src"] == ids["pkg/src"]
    assert entries["pkg"]["tests"] == ids["pkg/tests"]
    assert entries["pkg"]["pyproject.toml"] == ids["pkg/pyproject.toml"]


def test_auth_env_scopes_basic_auth_to_exact_origin_and_composes_git_config(
    repo: tuple[Path, Path],
) -> None:
    """git.auth_env scopes HTTP Basic auth to exact origin and composes GIT_CONFIG_*."""
    import base64

    clone, _ = repo

    # Empty token or non-HTTP(S) URL returns base_env unchanged with no GIT_CONFIG_*.
    plain_base = {"PATH": "/usr/bin"}
    assert git.auth_env("https://github.com/o/r.git", "", base_env=plain_base) == (
        plain_base
    )
    assert git.auth_env("git@github.com:o/r.git", "tok", base_env=plain_base) == (
        plain_base
    )
    assert git.auth_env("http://", "tok", base_env=plain_base) == plain_base

    # Exact origin scoping (strips default ports 80/443, keeps non-default ports/IPv6).
    expected_b64 = base64.b64encode(b"oauth2:s3cr3t").decode("ascii")
    env_port = git.auth_env(
        "http://localhost:3000/org/repo.git", "s3cr3t", base_env=plain_base
    )
    assert env_port["GIT_CONFIG_COUNT"] == "1"
    assert env_port["GIT_CONFIG_KEY_0"] == "http.http://localhost:3000.extraHeader"
    assert env_port["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: Basic {expected_b64}"

    env_default_http = git.auth_env(
        "http://forge.example:80/org/repo.git", "s3cr3t", base_env=plain_base
    )
    assert (
        env_default_http["GIT_CONFIG_KEY_0"] == "http.http://forge.example.extraHeader"
    )

    env_default_https = git.auth_env(
        "https://GITHUB.COM:443/org/repo.git", "s3cr3t", base_env=plain_base
    )
    assert (
        env_default_https["GIT_CONFIG_KEY_0"] == "http.https://github.com.extraHeader"
    )

    env_ipv6 = git.auth_env(
        "http://[::1]:8080/org/repo.git",
        "s3cr3t",
        username="gitlab-ci-token",
        base_env=plain_base,
    )
    ipv6_b64 = base64.b64encode(b"gitlab-ci-token:s3cr3t").decode("ascii")
    assert env_ipv6["GIT_CONFIG_KEY_0"] == "http.http://[::1]:8080.extraHeader"
    assert env_ipv6["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: Basic {ipv6_b64}"

    # Composes with pre-existing GIT_CONFIG_* entries without overwriting them.
    preexisting = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.longpaths",
        "GIT_CONFIG_VALUE_0": "true",
    }
    composed = git.auth_env(
        "https://forge.example.invalid/acme/demo.git", "s3cr3t", base_env=preexisting
    )
    assert composed["GIT_CONFIG_COUNT"] == "2"
    assert composed["GIT_CONFIG_KEY_0"] == "core.longpaths"
    assert composed["GIT_CONFIG_VALUE_0"] == "true"
    assert (
        composed["GIT_CONFIG_KEY_1"] == "http.https://forge.example.invalid.extraHeader"
    )
    assert composed["GIT_CONFIG_VALUE_1"] == f"AUTHORIZATION: Basic {expected_b64}"

    # Real git reads both entries cleanly from the composed environment.
    live_env = git.auth_env("https://forge.example.invalid/acme/demo.git", "s3cr3t")
    got = git.run(
        clone,
        "config",
        "--get-all",
        "http.https://forge.example.invalid.extraHeader",
        env=live_env,
    ).strip()
    assert got == f"AUTHORIZATION: Basic {expected_b64}"


def _count_git(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Every git process the package starts from here on, by its arguments."""
    asked: list[tuple[str, ...]] = []
    call = _ops.call

    def counted(root: Path, *args: str, **kwargs: Any) -> Any:
        asked.append(args)
        return call(root, *args, **kwargs)

    monkeypatch.setattr(_ops, "call", counted)
    return asked


def test_the_texts_of_many_objects_come_from_one_git_process(
    repo: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    with pytest.raises(git.GitError, match="cat-file"):
        git.object_texts(tmp_path / "rig", ["HEAD:seed.txt"])

    # Sizes are counted in bytes, so text wider than a byte and bytes
    # that are no text at all must leave the next answer where it is.
    (clone / "wide.txt").write_bytes("caf\u00e9\r\nnext\r".encode())
    (clone / "raw.bin").write_bytes(b"\xff\x00\n missing\n")
    (clone / "empty.txt").write_bytes(b"")
    (clone / "folder").mkdir()
    (clone / "folder" / "in.txt").write_bytes(b"in\n")
    _git(clone, "-c", "core.autocrlf=false", "add", "-A")
    _git(clone, "-c", "core.autocrlf=false", "commit", "-q", "-m", "feat: texts")

    asked = _count_git(monkeypatch)
    assert git.object_texts(clone, []) == {}
    assert asked == []
    assert git.object_texts(
        clone,
        [
            "HEAD:wide.txt",
            "HEAD:no such file",
            "HEAD:raw.bin",
            "HEAD:folder",
            "HEAD:empty.txt",
            ":folder/in.txt",
            "HEAD:wide.txt",
        ],
    ) == {
        "HEAD:wide.txt": "caf\u00e9\nnext\n",
        "HEAD:no such file": None,
        "HEAD:raw.bin": "\ufffd\x00\n missing\n",
        "HEAD:folder": None,
        "HEAD:empty.txt": "",
        ":folder/in.txt": "in\n",
    }
    assert len(asked) == 1


def test_an_object_name_with_a_line_break_is_asked_for_alone(
    repo: tuple[Path, Path],
) -> None:
    clone, _ = repo
    blob = _git(clone, "rev-parse", "HEAD:seed.txt").strip()
    tree = subprocess.run(
        ["git", "mktree", "-z"],
        cwd=clone,
        input=f"100644 blob {blob}\ttwo\nlines\0".encode(),
        capture_output=True,
        check=True,
    ).stdout.decode()
    named = f"{tree.strip()}:two\nlines"
    assert git.object_texts(clone, [named, "HEAD:seed.txt", "HEAD:no\nfile"]) == {
        named: "seed\n",
        "HEAD:seed.txt": "seed\n",
        "HEAD:no\nfile": None,
    }


def test_the_git_directories_are_read_without_git_at_the_top_of_a_checkout(
    repo: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, origin = repo
    below = clone / "below"
    below.mkdir()
    linked = tmp_path / "linked"
    _git(clone, "worktree", "add", "-q", str(linked))
    asked = _count_git(monkeypatch)

    # What ``.git`` beside the root cannot answer, git does.
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(git.GitError):
        git.git_dirs(outside)
    assert git.git_dirs(below).own.samefile(clone / ".git")
    assert git.git_dirs(origin) == git.GitDirs(origin, origin)
    with monkeypatch.context() as hook:
        hook.setenv("GIT_DIR", str(origin))
        assert git.git_dirs(clone).own.samefile(origin)
    assert len(asked) == 4
    asked.clear()

    main = git.git_dirs(clone)
    assert main == git.GitDirs(clone / ".git", clone / ".git")
    assert not main.linked
    tree = git.git_dirs(linked)
    assert tree.linked
    assert tree.own.samefile(_git(linked, "rev-parse", "--absolute-git-dir").strip())
    assert tree.common.samefile(clone / ".git")
    assert asked == []


def test_the_working_tree_id_reads_the_index_a_hook_names(
    repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    (clone / ".git" / "info").mkdir(exist_ok=True)
    (clone / ".git" / "info" / "exclude").write_text("kept.txt\n")
    (clone / "kept.txt").write_text("kept\n")
    plain = git.working_tree_id(clone)
    named = clone / ".git" / "named-index"
    shutil.copy2(clone / ".git" / "index", named)
    monkeypatch.setenv("GIT_INDEX_FILE", str(named))
    _git(clone, "add", "-f", "kept.txt")
    # An ignored file counts once an index tracks it, and only the named one does.
    assert git.working_tree_id(clone) != plain
    monkeypatch.delenv("GIT_INDEX_FILE")
    assert git.working_tree_id(clone) == plain


def test_the_paths_between_two_commits_are_asked_of_git_once(
    repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    clone, _ = repo
    base = git.sha_of(clone, "HEAD")
    _git(clone, "switch", "-q", "-c", "feat/side")
    _commit(clone, "side.txt", "side\n", "feat: side")
    side = git.sha_of(clone, "HEAD")
    _git(clone, "switch", "-q", "main")
    _commit(clone, "b.txt", "b\n", "feat: b")
    main = git.sha_of(clone, "HEAD")

    asked = _count_git(monkeypatch)

    # A commit this clone lacks is a failure each time, and never kept.
    for _ in range(2):
        with pytest.raises(git.GitError):
            git.paths_between(clone, "1" * 40, main)
    assert len(asked) == 2
    asked.clear()

    for _ in range(2):
        assert git.paths_between(clone, main, side) == ("b.txt", "side.txt")
        assert git.paths_between(clone, main, side, since_fork=True) == ("side.txt",)
    assert len(asked) == 2
    asked.clear()

    # A branch can move, so its answer is read each time.
    assert git.paths_between(clone, base, "main") == ("b.txt",)
    _git(clone, "mv", "b.txt", "c d.txt")
    _git(clone, "commit", "-q", "-m", "refactor: move b")
    assert git.paths_between(clone, base, "main") == ("c d.txt",)
    assert len(asked) == 2
    # A moved file is two paths: the one it left and the one it has.
    assert git.paths_between(clone, main, "main") == ("b.txt", "c d.txt")
