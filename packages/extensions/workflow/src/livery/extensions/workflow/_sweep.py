"""Merged worktree and merged branch cleanup for the workflow extension.

Registered under footman's ``footman.sweepers`` entry point and run by
``fm janitor``, ``fm finish``, ``fm start``, and ``fm sync`` (via the
``sync.branch`` hook).
"""

from __future__ import annotations

import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import livery.footman as footman
from livery import git
from livery.forge import Repository
from livery.workshop import this_repository, workspace_root

#: The workflow's worktree directory under the runner's data directory.
WORKTREES = "worktrees"


def sweep(
    *, data_dir: Path, config_dir: Path, dry_run: bool, now: datetime, **facts: Any
) -> list[str]:
    """The workflow's sweep, footman's sweeper contract; the lines to print."""
    del config_dir, now
    root = facts["root"] if "root" in facts else workspace_root()
    default_root = data_dir / WORKTREES
    lines = sweep_worktrees(default_root, dry_run=dry_run)
    if root is not None:
        from livery.extensions.workflow._start import worktree_home

        custom = worktree_home(root)
        try:
            in_default = custom.resolve().is_relative_to(default_root.resolve())
        except OSError:
            in_default = False
        if not in_default:
            lines += sweep_worktrees_in(custom, dry_run=dry_run)
    lines += sweep_branches(root, dry_run=dry_run)
    return lines


def _gitdir(tree: Path) -> Path | None:
    """The linked git directory a worktree's ``.git`` file names, or None."""
    marker = tree / ".git"
    if not marker.is_file():
        return None
    text = marker.read_text("utf-8").strip()
    if not text.startswith("gitdir:"):
        return None
    return Path(text[len("gitdir:") :].strip())


def _remove_worktree(tree: Path, gitdir: Path | None) -> None:
    """Remove *tree* through its checkout's git when that checkout exists."""
    if gitdir is not None and gitdir.exists():
        checkout = gitdir.parent.parent.parent
        try:
            git.run(checkout, "worktree", "remove", "--force", str(tree))
            return
        except git.GitError:
            pass
    shutil.rmtree(tree, ignore_errors=True)
    if gitdir is not None and gitdir.exists():
        with _quiet():
            git.run(gitdir.parent.parent.parent, "worktree", "prune")


class _quiet:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> bool:
        return True


def _forge_root(tree: Path, gitdir: Path) -> Path:
    """The checkout whose forge contract answers for *tree*."""
    checkout = gitdir.parent.parent.parent
    return checkout if (checkout / "workshop.toml").is_file() else tree


def _repository(tree: Path) -> Repository:
    return this_repository(tree)


def _done(
    forge_root: Path, number: int | None, branch: str, tree: Path
) -> tuple[bool, str, str]:
    """Whether the work landed, why or why not, and the merged pull request's head."""
    from livery.extensions.workflow._submit import merged_pull_request

    try:
        repo = _repository(forge_root)
        pull = merged_pull_request(repo, tree, branch)
        head = pull.head_sha if pull is not None else ""
        if number is not None:
            work = repo.issue.get(number)
            if work is not None and work.state == "closed":
                live = repo.pr.find_by_head(branch) if pull is None else None
                if live is not None and live.state == "open":
                    return (
                        False,
                        f"issue #{number} is closed, but PR #{live.number}"
                        " is open from its branch",
                        "",
                    )
                return True, f"issue #{number} is closed", head
        if pull is not None:
            return True, f"PR #{pull.number} merged", head
    except Exception as error:
        return False, f"the forge could not be asked ({error})", ""
    if number is None:
        return False, "no merged pull request", ""
    return False, f"issue #{number} is open", ""


def _in_tree(path: Path, tree: Path) -> bool:
    """Whether *path* is *tree* or lies inside it."""
    try:
        path.resolve().relative_to(tree.resolve())
    except (OSError, ValueError):
        return False
    return True


def finish_worktree(
    tree: Path,
    *,
    name: str = "",
    dry_run: bool = False,
    allow_chdir: bool = False,
) -> tuple[bool, str]:
    """Remove linked worktree *tree* and its local branch when its work landed."""
    from livery.extensions.workflow._submit import only_local_work

    label = name or f"{tree.parent.name}/{tree.name}"
    verb = "would remove" if dry_run else "removed"
    gitdir = _gitdir(tree)
    if gitdir is None:
        return False, f"worktree {label}: not a linked worktree; kept"
    if not gitdir.exists():
        if not dry_run:
            _remove_worktree(tree, None)
        return True, f"worktree {label}: its checkout is gone; {verb}"
    head, _, _rest = tree.name.partition("-")
    number = int(head) if head.isdigit() else None
    try:
        branch = git.current_branch(tree)
    except git.GitError as error:
        return False, f"worktree {label}: git could not answer ({error}); kept"
    done, why, merged_head = _done(_forge_root(tree, gitdir), number, branch, tree)
    if not done:
        return False, f"worktree {label}: {why}; kept"
    try:
        only_local = only_local_work(tree, branch, merged_head=merged_head)
    except git.GitError as error:
        return False, f"worktree {label}: git could not answer ({error}); kept"
    if only_local:
        return False, f"worktree {label}: {why}, but it holds {only_local}; kept"
    try:
        standing_here = _in_tree(Path.cwd(), tree)
    except OSError:
        standing_here = False
    if standing_here and not allow_chdir:
        return (
            False,
            f"worktree {label}: {why}, but this process stands inside it;"
            f" `{footman.prog()} finish` removes it",
        )
    if not dry_run:
        checkout = gitdir.parent.parent.parent
        moved = False
        if standing_here:
            os.chdir(checkout)
            moved = True
        _remove_worktree(tree, gitdir)
        if branch and branch != "main" and git.local_branch_exists(checkout, branch):
            git.delete_branch(checkout, branch)
        if moved:
            print(f"  this shell's directory is gone: cd {checkout}")
    return True, f"worktree {label}: {why}, nothing only here; {verb}"


def sweep_worktrees(home: Path, *, dry_run: bool) -> list[str]:
    """Sweep every ``<repo>/<number>-<slug>`` worktree under *home*; the lines."""
    lines: list[str] = []
    if not home.is_dir():
        return lines
    for repo_dir in sorted(p for p in home.iterdir() if p.is_dir()):
        for tree in sorted(p for p in repo_dir.iterdir() if p.is_dir()):
            _went, line = finish_worktree(
                tree, name=f"{repo_dir.name}/{tree.name}", dry_run=dry_run
            )
            lines.append(line)
    return lines


def sweep_worktrees_in(directory: Path, *, dry_run: bool) -> list[str]:
    """Sweep linked git worktrees directly inside *directory*; ignore non-worktrees."""
    lines: list[str] = []
    if not directory.is_dir():
        return lines
    for tree in sorted(p for p in directory.iterdir() if p.is_dir()):
        if _gitdir(tree) is None:
            continue
        _went, line = finish_worktree(
            tree, name=f"{directory.name}/{tree.name}", dry_run=dry_run
        )
        lines.append(line)
    return lines


def sweep_branches(
    root: Path | None, *, dry_run: bool, allow_switch: bool = False
) -> list[str]:
    """Drop local branches whose pull request merged and took their tip."""
    if root is None:
        return []
    from livery.extensions.workflow._submit import worktree_for

    try:
        current = git.current_branch(root)
        branches = git.local_branches(root, "")
    except git.GitError as error:
        return [f"branches: git could not answer ({error}); kept"]
    lines: list[str] = []
    for branch in branches:
        if branch == "main" or worktree_for(root, branch):
            continue
        _went, line = finish_branch(
            root,
            branch,
            current=current,
            dry_run=dry_run,
            allow_switch=allow_switch,
        )
        lines.append(line)
    return lines


def finish_branch(
    root: Path,
    branch: str,
    *,
    current: str,
    dry_run: bool,
    allow_switch: bool = False,
    repo: Repository | None = None,
) -> tuple[bool, str]:
    """Drop *branch* when its pull request merged and took its tip; whether it went."""
    from livery.extensions.workflow._submit import (
        merged_pull_request,
        only_local_work,
        teardown_branch,
    )

    try:
        resolved = repo if repo is not None else _repository(root)
        found = merged_pull_request(resolved, root, branch)
    except Exception as error:
        return False, f"branch {branch}: the forge could not be asked ({error}); kept"
    if found is None:
        return False, f"branch {branch}: no merged pull request; kept"
    only_local = only_local_work(root, branch, merged_head=found.head_sha)
    if only_local:
        return False, (
            f"branch {branch}: PR #{found.number} merged, but it holds"
            f" {only_local}; kept"
        )
    if branch == current:
        if not allow_switch:
            return False, (
                f"branch {branch}: PR #{found.number} merged, but the checkout"
                f" stands on it; `{footman.prog()} sync` steps off it"
            )
        if dry_run:
            return (
                True,
                f"branch {branch}: PR #{found.number} merged, nothing only here;"
                " would step off onto main and remove",
            )
        teardown_branch(resolved, root, branch, "main")
        return (
            True,
            f"branch {branch}: PR #{found.number} merged, nothing only here;"
            " stepped off onto main and removed",
        )
    if not dry_run:
        git.delete_branch(root, branch)
    verb = "would remove" if dry_run else "removed"
    return (
        True,
        f"branch {branch}: PR #{found.number} merged, nothing only here; {verb}",
    )


sweep_branch = finish_branch


def _is_linked_worktree(root: Path) -> bool:
    """Whether *root* is a linked worktree rather than the main checkout."""
    try:
        git_dir = git.run(root, "rev-parse", "--git-dir").strip()
        common_dir = git.run(root, "rev-parse", "--git-common-dir").strip()
    except git.GitError:
        return False
    return git_dir != common_dir


def _matching_worktree(home: Path, ref: str, number: int | None) -> Path | None:
    """The linked worktree under *home* matching *ref* or issue/PR *number*."""
    if not home.is_dir():
        return None
    for tree in sorted(p for p in home.iterdir() if p.is_dir()):
        if tree.name == ref:
            return tree
        if number is not None and tree.name.startswith(f"{number}-"):
            return tree
        try:
            if git.current_branch(tree) == ref:
                return tree
        except git.GitError:
            continue
    return None


def _matching_branch(root: Path, ref: str, number: int | None) -> str:
    """The local branch in *root* matching *ref* or issue/PR *number*, or empty."""
    branches = git.local_branches(root, "")
    if ref in branches:
        return ref
    if number is not None:
        needle = f"/{number}-"
        for branch in branches:
            if needle in branch:
                return branch
    return ""


def finish_flow(
    root: Path,
    ref: str = "",
    *,
    all_: bool = False,
    dry_run: bool = False,
) -> None:
    """Clean up finished work: one branch/worktree, or every landed one with *all_*."""
    from livery.extensions.workflow._start import worktree_home
    from livery.extensions.workflow._submit import parse_number
    from livery.footman import fail

    if ref and all_:
        fail("name a branch or issue, or pass --all, not both")
    linked = _is_linked_worktree(root)
    main_root = git.main_checkout(root) if linked else root
    home = worktree_home(main_root)

    if all_:
        lines: list[str] = []
        if home.is_dir():
            for tree in sorted(p for p in home.iterdir() if p.is_dir()):
                if _gitdir(tree) is None:
                    continue
                if linked and tree.resolve() == root.resolve():
                    continue
                _went, line = finish_worktree(
                    tree,
                    name=f"{home.name}/{tree.name}",
                    dry_run=dry_run,
                )
                lines.append(line)
        if linked:
            _went, line = finish_worktree(
                root,
                name=f"{root.parent.name}/{root.name}",
                dry_run=dry_run,
                allow_chdir=True,
            )
            lines.append(line)
        lines.extend(
            sweep_branches(main_root, dry_run=dry_run, allow_switch=not linked)
        )
        if not lines:
            print("  nothing finished to clean up")
            return
        for line in lines:
            print(f"  {line}")
        return

    if ref:
        number = parse_number(ref)
        matched_tree = _matching_worktree(home, ref, number)
        if matched_tree is not None:
            went, line = finish_worktree(
                matched_tree,
                name=f"{matched_tree.parent.name}/{matched_tree.name}",
                dry_run=dry_run,
                allow_chdir=linked and matched_tree.resolve() == root.resolve(),
            )
            if not went:
                fail(line)
            print(f"  {line}")
            return
        branch = _matching_branch(main_root, ref, number)
        if branch:
            current = git.current_branch(main_root)
            went, line = finish_branch(
                main_root,
                branch,
                current=current,
                dry_run=dry_run,
                allow_switch=not linked,
            )
            if not went:
                fail(line)
            print(f"  {line}")
            return
        fail(f"no worktree or local branch matches {ref!r}")

    if linked:
        went, line = finish_worktree(
            root,
            name=f"{root.parent.name}/{root.name}",
            dry_run=dry_run,
            allow_chdir=True,
        )
        if not went:
            fail(line)
        print(f"  {line}")
        return

    current = git.current_branch(root)
    if not current or current == "main":
        fail("already on main: name a branch or issue, or pass --all")
    went, line = finish_branch(
        root, current, current=current, dry_run=dry_run, allow_switch=True
    )
    if not went:
        fail(line)
    print(f"  {line}")
