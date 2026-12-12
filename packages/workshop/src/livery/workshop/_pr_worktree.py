"""Global ``--pr=<N>`` worktree selector: target a pull request's local worktree.

Registers the plugin global option ``--pr`` and a ``pre_tasks`` hook
that resolves ``--pr=<N>`` to the local git worktree holding pull
request ``#N``'s head branch and hands execution off into that worktree
directory (just like ``-C=<worktree>``, stripping ``--pr`` so the
re-entered invocation never loops).

When ``--pr`` is omitted, nothing runs: standing inside a worktree shell
keeps working unchanged. ``--pr`` and ``-C``/``--directory`` are
mutually exclusive.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from livery import git
from livery.footman import GlobalOption, Invocation, fail, pre_tasks, prog
from livery.workshop._extensions import workspace_root

if TYPE_CHECKING:
    from livery.forge import Repository

#: Global option selecting a pull request's local worktree by PR number.
PR = GlobalOption(
    "pr",
    int,
    default=None,
    help="run in the local worktree for pull request #N",
)

#: Local git refs that a fetch may already hold for pull/merge request #N.
_PR_REF_TEMPLATES: tuple[str, ...] = (
    "refs/pull/{number}/head",
    "refs/remotes/origin/pull/{number}/head",
    "refs/merge-requests/{number}/head",
    "refs/remotes/origin/merge-requests/{number}/head",
)


@dataclass(frozen=True)
class _Worktree:
    """One worktree entry parsed from ``git worktree list --porcelain``."""

    path: Path
    head: str
    branch: str


def _repo_root(start: Path) -> Path | None:
    """The workspace root or git checkout root containing *start*, or None."""
    root = workspace_root(start)
    if root is not None:
        return root
    try:
        top = git.run(start, "rev-parse", "--show-toplevel").strip()
    except git.GitError:
        return None
    return Path(top) if top else None


def _worktrees(root: Path) -> tuple[_Worktree, ...]:
    """Every existing git worktree attached to *root*'s repository."""
    try:
        listing = git.run(root, "worktree", "list", "--porcelain")
    except git.GitError as error:
        fail(f"--pr: could not list git worktrees: {error}")
    entries: list[_Worktree] = []
    current: dict[str, str] = {}
    for line in [*listing.splitlines(), ""]:
        if not line.strip():
            raw_path = current.get("worktree", "")
            if raw_path:
                path = Path(raw_path)
                if path.is_dir():
                    branch_ref = current.get("branch", "")
                    branch = (
                        branch_ref.removeprefix("refs/heads/")
                        if branch_ref.startswith("refs/heads/")
                        else ""
                    )
                    entries.append(
                        _Worktree(
                            path=path,
                            head=current.get("HEAD", ""),
                            branch=branch,
                        )
                    )
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    return tuple(entries)


def _local_pr_worktree(
    root: Path, number: int, worktrees: tuple[_Worktree, ...]
) -> Path | None:
    """Resolve PR *number* from local git PR refs without hitting the forge.

    Matches only an unambiguous non-main worktree whose ``HEAD`` equals
    an exact local PR ref (e.g. ``refs/pull/<N>/head``). Falls through
    to ``None`` when no local ref exists or when the match is ambiguous.
    """
    for template in _PR_REF_TEMPLATES:
        ref = template.format(number=number)
        try:
            sha = git.object_id(root, ref)
        except git.GitError:
            continue
        if not sha:
            continue
        matches = [
            wt
            for wt in worktrees
            if wt.head == sha and wt.branch and wt.branch != "main"
        ]
        if len(matches) == 1:
            return matches[0].path
    return None


def _repository(root: Path) -> Repository:
    """Lazily open this workspace's forge repository (keeps mount import-light)."""
    from livery.workshop._forge_lane import this_repository

    return this_repository(root)


def resolve_pr_worktree(root: Path, number: int) -> Path:
    """Locate the local git worktree holding pull request *number*'s branch.

    Checks local PR refs first; otherwise queries the forge via
    ``repo.pr.get(number)`` for the pull request's ``head_branch`` and
    matches it against ``git worktree list --porcelain``. Refuses
    cleanly when the pull request does not exist or has no local
    worktree.
    """
    from livery.forge import ForgeError

    worktrees = _worktrees(root)
    local = _local_pr_worktree(root, number, worktrees)
    if local is not None:
        return local
    try:
        repo = _repository(root)
        pr = repo.pr.get(number)
    except ForgeError as error:
        fail(f"--pr={number}: could not look up pull request #{number}: {error}")
    if pr is None:
        fail(f"--pr={number}: pull request #{number} not found")
    branch = pr.head_branch
    if not branch:
        fail(f"--pr={number}: pull request #{number} has no head branch")
    for wt in worktrees:
        if wt.branch == branch:
            return wt.path
    fail(
        f"--pr={number}: no local worktree found for PR #{number} "
        f"(branch {branch!r}); run `{prog()} start pr/{number}` to check it out"
    )


def _parse_pr_number(raw: object) -> int:
    """Parse the raw lexical ``--pr`` value into a positive PR number."""
    if not isinstance(raw, str) or not raw:
        fail("--pr expects a pull request number, attached: --pr=<N>")
    if not raw.isdigit() or int(raw) <= 0:
        fail(f"--pr expects a positive integer pull request number (got {raw!r})")
    return int(raw)


@pre_tasks
def select_pr_worktree(inv: Invocation) -> None:
    """Hand off execution to the local worktree for ``--pr=<N>`` when given."""
    if "pr" not in inv.cli:
        return
    if inv.cli.get("directory"):
        fail("--pr and -C/--directory cannot be used together; pass one")
    number = _parse_pr_number(inv.cli.get("pr"))
    cwd = Path(inv.cwd or ".")
    root = _repo_root(cwd)
    if root is None:
        fail(f"--pr={number}: not inside a git repository")
    target = resolve_pr_worktree(root, number)
    if cwd.resolve() != target.resolve():
        inv.redirect(target, strip=("--pr",))
