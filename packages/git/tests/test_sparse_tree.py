"""In-process sparse-checkout, tree-glob blob, and index path readers."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from dulwich.objects import Blob, Commit, ObjectID, RawObjectID, Tree
from dulwich.repo import Repo

from git_seeds import IDENTITY, run_git
from livery import git
from livery.git import _objects
from livery.git.testing import counting_spawns


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    run_git(path, "init", "-q", "-b", "main")
    return path


def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _commit_files(root: Path, files: dict[str, str], message: str = "seed") -> str:
    _write_files(root, files)
    run_git(root, "add", "-A")
    run_git(root, "commit", "-q", "-m", message)
    return run_git(root, "rev-parse", "HEAD").strip()


def test_non_git_and_unborn_head_return_false_or_empty(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with counting_spawns() as counts:
        assert not git.is_sparse_checkout(plain)
        assert git.tree_glob_blobs(plain) == {}
        assert git.index_paths(plain) == frozenset()
    assert counts == {}

    unborn = _init_repo(tmp_path / "unborn")
    with counting_spawns() as counts:
        assert not git.is_sparse_checkout(unborn)
        assert git.tree_glob_blobs(unborn) == {}
        assert git.index_paths(unborn) == frozenset()
    assert counts == {}

    normal = _init_repo(tmp_path / "normal")
    _commit_files(normal, {"packages/a/workshop.toml": 'name = "a"\n'})
    with counting_spawns() as counts:
        assert not git.is_sparse_checkout(normal)
        assert git.tree_glob_blobs(normal, ref="does-not-exist") == {}
        assert git.index_paths(normal) == frozenset({"packages/a/workshop.toml"})
    assert counts == {}


def test_sparse_checkout_cone_enable_and_disable(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit_files(
        repo,
        {
            "README.md": "root\n",
            "packages/a/workshop.toml": 'name = "a"\n',
            "packages/b/workshop.toml": 'name = "b"\n',
        },
    )
    assert not git.is_sparse_checkout(repo)

    run_git(repo, "sparse-checkout", "set", "--cone", "packages/a")
    assert (repo / "packages" / "a" / "workshop.toml").is_file()
    assert not (repo / "packages" / "b").exists()
    with counting_spawns() as counts:
        assert git.is_sparse_checkout(repo)
    assert counts == {}

    run_git(repo, "sparse-checkout", "disable")
    assert (repo / "packages" / "b" / "workshop.toml").is_file()
    with counting_spawns() as counts:
        assert not git.is_sparse_checkout(repo)
    assert counts == {}


def test_sparse_checkout_config_precedence_and_edge_cases(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit_files(repo, {"packages/a/workshop.toml": 'name = "a"\n'})
    gitdir = repo / ".git"
    sparse_file = gitdir / "info" / "sparse-checkout"

    # Enabled in repository config, but no sparse-checkout file yet -> False.
    run_git(repo, "config", "core.sparseCheckout", "true")
    assert not git.is_sparse_checkout(repo)

    # Empty / whitespace-only sparse-checkout file -> False.
    sparse_file.parent.mkdir(parents=True, exist_ok=True)
    sparse_file.write_text("  \n\t\n", encoding="utf-8")
    assert not git.is_sparse_checkout(repo)

    # Non-empty sparse-checkout file -> True for all git truthy values.
    sparse_file.write_text("/*\n!/*/\n/packages/a/\n", encoding="utf-8")
    for truthy in ("true", "TRUE", "yes", "on", "1"):
        run_git(repo, "config", "core.sparseCheckout", truthy)
        assert git.is_sparse_checkout(repo), truthy

    # Falsy values -> False.
    for falsy in ("false", "0", "no", "off"):
        run_git(repo, "config", "core.sparseCheckout", falsy)
        assert not git.is_sparse_checkout(repo), falsy

    # config.worktree present without core.sparseCheckout falls back to repo config.
    run_git(repo, "config", "core.sparseCheckout", "true")
    wt_cfg = gitdir / "config.worktree"
    wt_cfg.write_text("[core]\n\tbare = false\n", encoding="utf-8")
    assert git.is_sparse_checkout(repo)

    # Explicit core.sparseCheckout = false in config.worktree overrides repo config.
    wt_cfg.write_text("[core]\n\tsparseCheckout = false\n", encoding="utf-8")
    assert not git.is_sparse_checkout(repo)


def test_linked_worktree_sparse_checkout_and_index_paths(tmp_path: Path) -> None:
    main = _init_repo(tmp_path / "main")
    _commit_files(
        main,
        {
            "packages/a/workshop.toml": 'name = "a"\n',
            "packages/b/workshop.toml": 'name = "b"\n',
            "packages/c/workshop.toml": 'name = "c"\n',
        },
    )
    wt = tmp_path / "wt"
    run_git(main, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
    run_git(wt, "sparse-checkout", "set", "--cone", "packages/a")

    with counting_spawns() as counts:
        assert git.is_sparse_checkout(wt)
        assert not git.is_sparse_checkout(main)
        assert git.index_paths(wt) == frozenset(
            {
                "packages/a/workshop.toml",
                "packages/b/workshop.toml",
                "packages/c/workshop.toml",
            }
        )
    assert counts == {}

    # git rm inside the worktree updates only the worktree's index.
    run_git(wt, "rm", "-q", "packages/a/workshop.toml")
    with counting_spawns() as counts:
        assert git.index_paths(wt) == frozenset(
            {"packages/b/workshop.toml", "packages/c/workshop.toml"}
        )
        assert "packages/a/workshop.toml" in git.index_paths(main)
    assert counts == {}


def test_sparse_index_expands_sparse_directory_entries(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit_files(
        repo,
        {
            "packages/a/workshop.toml": 'name = "a"\n',
            "packages/b/workshop.toml": 'name = "b"\n',
            "packages/b/src/mod.py": "x = 1\n",
        },
    )
    run_git(repo, "sparse-checkout", "set", "--cone", "--sparse-index", "packages/a")

    with counting_spawns() as counts:
        assert git.is_sparse_checkout(repo)
        assert git.index_paths(repo) == frozenset(
            {
                "packages/a/workshop.toml",
                "packages/b/workshop.toml",
                "packages/b/src/mod.py",
            }
        )
    assert counts == {}

    run_git(repo, "rm", "-q", "packages/a/workshop.toml")
    with counting_spawns() as counts:
        assert git.index_paths(repo) == frozenset(
            {"packages/b/workshop.toml", "packages/b/src/mod.py"}
        )
    assert counts == {}


def test_tree_glob_blobs_200_packages_performance_and_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = _init_repo(tmp_path / "scale")
    files: dict[str, bytes] = {
        "not-a-dir": b"plain file at top level\n",
        "other/ignored/workshop.toml": b'name = "ignored"\n',
    }
    expected: dict[str, bytes] = {}
    for index in range(100):
        app_ws = f"apps/app-{index:03d}/workshop.toml"
        app_py = f"apps/app-{index:03d}/pyproject.toml"
        app_src = f"apps/app-{index:03d}/src/mod.py"
        lib_ws = f"libs/lib-{index:03d}/workshop.toml"
        lib_py = f"libs/lib-{index:03d}/pyproject.toml"
        lib_md = f"libs/lib-{index:03d}/README.md"

        files[app_ws] = expected[app_ws] = f'name = "app-{index:03d}"\n'.encode()
        files[app_py] = expected[app_py] = (
            f'[project]\nname = "app-{index:03d}"\n'.encode()
        )
        files[app_src] = b"VALUE = 1\n"
        files[lib_ws] = expected[lib_ws] = f'name = "lib-{index:03d}"\n'.encode()
        files[lib_py] = expected[lib_py] = (
            f'[project]\nname = "lib-{index:03d}"\n'.encode()
        )
        files[lib_md] = b"# lib\n"

    with _objects.opened(repo_root) as repo:
        sha = _objects.root_commit(
            repo,
            files,
            "synthetic 200-package tree",
            identity=IDENTITY,
            when=datetime(2026, 1, 1, tzinfo=UTC),
        )
        _objects.point(repo, b"refs/heads/main", sha)
    run_git(repo_root, "repack", "-adq")

    blob_reads = 0
    with _objects.opened(repo_root) as repo:
        orig_get_raw = repo.object_store.get_raw

        def counting_get_raw(name: RawObjectID | ObjectID) -> tuple[int, bytes]:
            nonlocal blob_reads
            type_num, raw = orig_get_raw(name)
            if type_num == Blob.type_num:
                blob_reads += 1
            return type_num, raw

        monkeypatch.setattr(repo.object_store, "get_raw", counting_get_raw)
        head_sha = _objects.name_of(repo, "HEAD")
        spied = _objects.tree_glob_blobs(
            repo,
            head_sha,
            roots=("apps", "libs/", "missing-root", "not-a-dir"),
            filenames=("workshop.toml", "pyproject.toml"),
        )
    assert spied == expected
    # Out of 602 blobs in the tree, only the 400 matching manifests are read.
    assert blob_reads == 400

    with counting_spawns() as counts:
        blobs = git.tree_glob_blobs(
            repo_root,
            "HEAD",
            roots=("apps", "libs/", "missing-root", "not-a-dir"),
            filenames=("workshop.toml", "pyproject.toml"),
        )

    assert counts == {}
    assert len(blobs) == 400
    assert blobs == expected


def test_tree_glob_blobs_edge_branches_refs_and_gitlinks(tmp_path: Path) -> None:
    repo_root = _init_repo(tmp_path / "edges")
    _commit_files(
        repo_root,
        {
            "apps/a/workshop.toml": 'name = "a"\n',
            "apps/a/extra.txt": "extra\n",
            "top.toml": "x = 1\n",
        },
        message="v1 commit",
    )
    run_git(repo_root, "tag", "-a", "v1.0.0", "-m", "release v1")
    run_git(repo_root, "checkout", "-q", "-b", "feature")
    _commit_files(
        repo_root,
        {"apps/b/workshop.toml": 'name = "b"\n'},
        message="feature commit",
    )

    with counting_spawns() as counts:
        # Annotated tag ref resolves to v1 commit tree (no apps/b).
        at_tag = git.tree_glob_blobs(
            repo_root, ref="v1.0.0", roots=(), filenames=("workshop.toml",)
        )
        assert at_tag == {"apps/a/workshop.toml": b'name = "a"\n'}

        # Branch ref resolves to feature branch tree.
        at_branch = git.tree_glob_blobs(
            repo_root, ref="feature", roots=("/",), filenames=("workshop.toml",)
        )
        assert at_branch == {
            "apps/a/workshop.toml": b'name = "a"\n',
            "apps/b/workshop.toml": b'name = "b"\n',
        }

        # Empty filenames reads every blob in the walked subtree.
        all_under_apps_a = git.tree_glob_blobs(
            repo_root, ref="HEAD", roots=("apps/a",), filenames=()
        )
        assert all_under_apps_a == {
            "apps/a/workshop.toml": b'name = "a"\n',
            "apps/a/extra.txt": b"extra\n",
        }
    assert counts == {}

    # A tree containing a submodule gitlink (0o160000) is skipped cleanly.
    with _objects.opened(repo_root) as repo:
        blob = Blob.from_string(b'name = "sub"\n')
        repo.object_store.add_object(blob)
        tree = Tree()
        tree.add(b"workshop.toml", 0o100644, blob.id)
        tree.add(
            b"submod",
            0o160000,
            ObjectID(b"1111111111111111111111111111111111111111"),
        )
        repo.object_store.add_object(tree)
        commit = Commit()
        commit.tree = tree.id
        commit.author = commit.committer = b"tester <tester@example.invalid>"
        commit.author_time = commit.commit_time = 1700000000
        commit.author_timezone = commit.commit_timezone = 0
        commit.encoding = b"UTF-8"
        commit.message = b"with gitlink"
        repo.object_store.add_object(commit)
        _objects.point(repo, b"refs/heads/with-gitlink", commit.id)

    with counting_spawns() as counts:
        found = git.tree_glob_blobs(repo_root, ref="with-gitlink", filenames=())
        assert found == {"workshop.toml": b'name = "sub"\n'}
    assert counts == {}


def test_is_sparse_checkout_memoizes_and_invalidates_on_state_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`is_sparse_checkout` hits its memo until config or sparse files change."""
    import os
    from contextlib import AbstractContextManager

    from livery.git import _ops

    _ops._clear_sparse_checkout_cache()  # pyright: ignore[reportPrivateUsage]

    opens = 0
    real_opened = _objects.opened

    def counting_opened(root: Path) -> AbstractContextManager[object]:
        nonlocal opens
        opens += 1
        return real_opened(root)

    monkeypatch.setattr(_objects, "opened", counting_opened)

    # 1. Plain non-git directory memoizes False and invalidates after git init.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert not git.is_sparse_checkout(plain)
    assert not git.is_sparse_checkout(plain)
    assert opens == 1

    # Invalid .git file (not starting with gitdir:) also returns False cleanly.
    (plain / ".git").write_text("not-a-gitdir\n", encoding="utf-8")
    assert not git.is_sparse_checkout(plain)
    assert opens == 2
    (plain / ".git").unlink()

    _init_repo(plain)
    _commit_files(
        plain,
        {
            "packages/a/workshop.toml": 'name = "a"\n',
            "packages/b/workshop.toml": 'name = "b"\n',
        },
    )
    assert not git.is_sparse_checkout(plain)
    after_init_opens = opens
    assert after_init_opens > 2
    for _ in range(5):
        assert not git.is_sparse_checkout(plain)
    assert opens == after_init_opens

    # 2. Enabling sparse-checkout invalidates immediately and memoizes True.
    run_git(plain, "sparse-checkout", "set", "--cone", "packages/a")
    assert git.is_sparse_checkout(plain)
    after_enable = opens
    assert after_enable == after_init_opens + 1
    for _ in range(5):
        assert git.is_sparse_checkout(plain)
    assert opens == after_enable

    # 3. Editing info/sparse-checkout invalidates immediately.
    sparse_file = plain / ".git" / "info" / "sparse-checkout"
    sparse_file.write_text("   \n", encoding="utf-8")
    st = sparse_file.stat()
    os.utime(sparse_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    assert not git.is_sparse_checkout(plain)
    assert opens == after_enable + 1

    # 4. Disabling sparse-checkout and linked worktree toggling both invalidate.
    run_git(plain, "sparse-checkout", "disable")
    assert not git.is_sparse_checkout(plain)
    wt = tmp_path / "wt"
    run_git(plain, "worktree", "add", "-q", str(wt), "-b", "wt-memo")
    assert not git.is_sparse_checkout(wt)
    wt_before = opens
    assert not git.is_sparse_checkout(wt)
    assert opens == wt_before
    run_git(wt, "sparse-checkout", "set", "--cone", "packages/a")
    assert git.is_sparse_checkout(wt)
    assert opens == wt_before + 1
    assert not git.is_sparse_checkout(plain)

    # Separate gitdir (.git file without a commondir file) memoizes cleanly.
    sep_work = tmp_path / "sep-work"
    sep_git = tmp_path / "sep-git"
    sep_work.mkdir()
    run_git(sep_work, "init", "-q", "-b", "main", f"--separate-git-dir={sep_git}")
    assert not git.is_sparse_checkout(sep_work)
    sep_opens = opens
    assert not git.is_sparse_checkout(sep_work)
    assert opens == sep_opens

    # 5. Cache size bound evicts oldest entries cleanly.
    monkeypatch.setattr(_ops, "_SPARSE_CACHE_MAX", 2)
    _ops._clear_sparse_checkout_cache()  # pyright: ignore[reportPrivateUsage]
    for idx in range(3):
        other = tmp_path / f"other-{idx}"
        other.mkdir()
        assert not git.is_sparse_checkout(other)
    assert len(_ops._SPARSE_CHECKOUT_CACHE) == 2  # pyright: ignore[reportPrivateUsage]


def test_a_tree_is_read_from_the_repository_once_for_each_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sparse checkout asks for the same trees at every discovery."""
    root = _init_repo(tmp_path / "repo")
    _commit_files(
        root,
        {f"packages/{name}/workshop.toml": f'name = "{name}"\n' for name in "abc"},
    )
    run_git(root, "sparse-checkout", "set", "--cone", "--sparse-index", "packages/a")
    reads: list[bytes] = []
    tree_at, get_raw = _objects.tree_at, _objects._get_raw

    def counted_tree(repo: Repo, sha: bytes) -> Tree:
        reads.append(bytes(sha))
        return tree_at(repo, sha)

    def counted_raw(repo: Repo, sha: ObjectID) -> bytes:
        reads.append(bytes(sha))
        return get_raw(repo, sha)

    monkeypatch.setattr(_objects, "tree_at", counted_tree)
    monkeypatch.setattr(_objects, "_get_raw", counted_raw)
    paths = git.index_paths(root)
    blobs = git.tree_glob_blobs(root, filenames=("workshop.toml",))
    assert paths == set(blobs) == {f"packages/{n}/workshop.toml" for n in "abc"}
    assert reads
    reads.clear()
    assert git.index_paths(root) == paths
    again = git.tree_glob_blobs(root, filenames=("workshop.toml",))
    assert again == blobs
    assert reads == []

    # What a caller does to its answer stays with the caller.
    again.clear()
    assert git.tree_glob_blobs(root, filenames=("workshop.toml",)) == blobs
    # Every blob of a tree can be the whole repository, so that is not kept.
    assert git.tree_glob_blobs(root, filenames=()) == blobs
    reads.clear()
    assert git.tree_glob_blobs(root, filenames=()) == blobs
    assert reads

    # A new commit is a new tree, and the old answer does not stand for it.
    _commit_files(root, {"packages/a/workshop.toml": 'name = "z"\n'})
    moved = git.tree_glob_blobs(root, filenames=("workshop.toml",))
    assert moved["packages/a/workshop.toml"] == b'name = "z"\n'


def test_the_oldest_remembered_answer_goes_when_the_store_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_objects, "_REMEMBERED_MAX", 2)
    held: dict[str, str] = {}
    for key in ("one", "two", "three"):
        assert _objects.remembered(held, key, key.upper) == key.upper()
    assert held == {"two": "TWO", "three": "THREE"}
