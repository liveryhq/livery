"""Read-only workspace status board: worktrees, local branches, and open PRs.

Powers ``fm status --all`` and bare ``fm status`` on ``main``. Never mutates
git refs, worktrees, or forge state, and degrades cleanly when offline or
without a forge token by still showing every local worktree and branch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import livery.footman as footman
from livery import git
from livery.extensions.workflow._start import worktree_home
from livery.forge import ForgeError, Issue, PullRequest, Repository

_CLOSES_RE = re.compile(
    r"\b(?:closes|fixes|resolves)\s+#([1-9][0-9]*)\b", re.IGNORECASE
)
_BRANCH_ISSUE_RE = re.compile(r"^[a-z]+/([1-9][0-9]*)-")


@dataclass(frozen=True)
class BoardRow:
    """One row of the workspace status overview table."""

    branch: str
    worktree: str
    pr: str
    owner: str
    tree: str
    state: str
    next_step: str


@dataclass(frozen=True)
class _LocalWorktree:
    path: Path
    head: str
    branch: str
    is_main: bool


def _list_worktrees(root: Path) -> tuple[_LocalWorktree, ...]:
    """Parse ``git worktree list --porcelain`` without modifying anything."""
    res = git.call(root, "worktree", "list", "--porcelain")
    if res.code != 0:
        return ()
    main_resolved = git.main_checkout(root).resolve()
    entries: list[_LocalWorktree] = []
    current: dict[str, str] = {}
    for line in [*res.stdout.splitlines(), ""]:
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
                        _LocalWorktree(
                            path=path,
                            head=current.get("HEAD", ""),
                            branch=branch,
                            is_main=path.resolve() == main_resolved,
                        )
                    )
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    return tuple(entries)


def _display_worktree(path: Path, *, main_root: Path, home: Path, is_main: bool) -> str:
    """Compact, readable worktree location label."""
    if is_main:
        return "(main checkout)"
    resolved = path.resolve()
    try:
        rel = resolved.relative_to(main_root.resolve())
        return f"./{rel.as_posix()}"
    except ValueError:
        pass
    try:
        rel_home = resolved.relative_to(home.resolve())
        return rel_home.as_posix()
    except ValueError:
        pass
    return str(path)


def _base_ref(root: Path) -> str:
    """Best available local base ref for ahead/behind counts (no network)."""
    if git.sha_of(root, "origin/main"):
        return "origin/main"
    if git.sha_of(root, "main"):
        return "main"
    return ""


def _ahead_behind(root: Path, base_ref: str, target_ref: str) -> tuple[int, int]:
    """Return *(ahead, behind)* commits of *target_ref* relative to *base_ref*."""
    if not base_ref or not target_ref:
        return 0, 0
    res = git.call(
        root, "rev-list", "--left-right", "--count", f"{base_ref}...{target_ref}"
    )
    if res.code != 0:
        return 0, 0
    parts = res.stdout.strip().split()
    if len(parts) != 2:
        return 0, 0
    try:
        behind, ahead = int(parts[0]), int(parts[1])
    except ValueError:
        return 0, 0
    return ahead, behind


def _format_counts(ahead: int, behind: int) -> str:
    """Format ahead/behind counts in compact ASCII."""
    if ahead == 0 and behind == 0:
        return "=main"
    return f"+{ahead}/-{behind}"


def _tree_column(
    root: Path,
    *,
    tree_path: Path | None,
    branch: str,
    target_ref: str,
    base_ref: str,
    is_fork: bool = False,
) -> tuple[str, bool]:
    """Build the ``TREE`` column text and return *(text, dirty)*."""
    if tree_path is None and not target_ref:
        return ("remote (fork)" if is_fork else "remote"), False
    ahead, behind = _ahead_behind(root, base_ref, target_ref)
    delta = _format_counts(ahead, behind)
    dirty = False
    if tree_path is not None:
        try:
            dirty = not git.is_clean(tree_path)
        except git.GitError:
            dirty = False
        prefix = "dirty" if dirty else "clean"
        parts = [f"{prefix} {delta}"]
    else:
        parts = [f"branch {delta}"]
    if branch and git.remote_head(root, branch):
        r_ahead, r_behind = _ahead_behind(root, f"origin/{branch}", target_ref)
        if r_ahead:
            parts.append(f"+{r_ahead} unpushed")
        if r_behind:
            parts.append(f"-{r_behind} behind origin")
    return ", ".join(parts), dirty


def _linked_issue_number(branch: str, pr: PullRequest | None) -> int | None:
    """Extract linked issue number from PR body or ``<kind>/<N>-<slug>`` branch."""
    if pr is not None and pr.body:
        match = _CLOSES_RE.search(pr.body)
        if match is not None:
            return int(match.group(1))
    if branch:
        match = _BRANCH_ISSUE_RE.match(branch)
        if match is not None:
            return int(match.group(1))
    return None


def _resolve_owner(
    repo: Repository | None,
    branch: str,
    pr: PullRequest | None,
    issue_cache: dict[int, Issue | None],
) -> str:
    """Resolve OWNER: linked issue assignees -> PR author -> ``(unassigned)``."""
    issue_num = _linked_issue_number(branch, pr)
    if issue_num is not None and repo is not None:
        if issue_num not in issue_cache:
            try:
                issue_cache[issue_num] = repo.issue.get(issue_num)
            except ForgeError:
                issue_cache[issue_num] = None
        issue = issue_cache[issue_num]
        if issue is not None and issue.assignees:
            return ", ".join(issue.assignees)
    if pr is not None and pr.author:
        return pr.author
    return "(unassigned)"


def _merged_pr_for(repo: Repository, branch: str, head_sha: str) -> PullRequest | None:
    """Look up a merged pull request for *branch* or *head_sha* (best effort)."""
    try:
        found = repo.pr.find_by_head(branch, state="all") if branch else None
    except ForgeError:
        found = None
    if found is None and head_sha:
        try:
            found = repo.pr.find_by_head_sha(head_sha)
        except ForgeError:
            found = None
    return found if found is not None and found.merged else None


def _has_local_conflict(root: Path, base_branch: str, local_ref: str) -> bool:
    """Check merge conflicts locally without fetching from origin."""
    if not local_ref or not git.sha_of(root, f"origin/{base_branch}"):
        return False
    try:
        return git.conflicts_with_base(root, base_branch, head=local_ref)
    except git.GitError:
        return False


def _classify_open_pr(
    repo: Repository,
    root: Path,
    pr: PullRequest,
    *,
    local_ref: str,
    remote_only: bool,
) -> tuple[str, str]:
    """Return *(state, next_step)* for an open pull request without mutating git."""
    from livery.extensions.workflow._verdict import _extension_verdict

    prog = footman.prog()
    try:
        ext = _extension_verdict(repo, root, pr)
    except Exception:
        ext = None
    if ext is not None:
        nxt = (
            f"{prog} start pr/{pr.number}"
            if remote_only
            else f"{prog} status --pr={pr.number}"
        )
        return ext.state, nxt

    if _has_local_conflict(root, pr.base_branch, local_ref):
        nxt = f"{prog} start pr/{pr.number}" if remote_only else f"{prog} rebase"
        return "conflict", nxt

    try:
        combined = repo.checks.status(pr.head_sha)
    except ForgeError:
        nxt = (
            f"{prog} start pr/{pr.number}"
            if remote_only
            else f"{prog} status --pr={pr.number}"
        )
        return "open", nxt

    if combined.state == "failure":
        return "CI red", f"{prog} ci.logs --pr={pr.number}"
    if combined.state == "pending":
        return "CI running", f"{prog} status --pr={pr.number} --watch"
    if combined.state == "success":
        try:
            armed = repo.pr.is_armed(pr.number)
        except ForgeError:
            armed = False
        if armed:
            return "CI green (armed)", f"{prog} status --pr={pr.number}"
        nxt = (
            f"{prog} start pr/{pr.number}" if remote_only else f"{prog} submit --armed"
        )
        return "CI green", nxt
    nxt = (
        f"{prog} start pr/{pr.number}"
        if remote_only
        else f"{prog} status --pr={pr.number}"
    )
    return "open", nxt


def collect_board(
    root: Path,
    *,
    repo: Repository | None = None,
    offline_note: str = "",
) -> tuple[tuple[BoardRow, ...], str]:
    """Collect the read-only status board for *root* and any offline note.

    Returns:
        ``(rows, note)`` where *note* is non-empty when forge state could
        not be queried and local-only rows are shown instead.
    """
    prog = footman.prog()
    main_root = git.main_checkout(root) if (root / ".git").exists() else root
    home = worktree_home(main_root)
    base_ref = _base_ref(main_root)
    worktrees = _list_worktrees(main_root)
    local_branches = tuple(
        b for b in git.local_branches(main_root, "") if b and b != "main"
    )

    note = offline_note
    open_prs: tuple[PullRequest, ...] = ()
    active_repo = repo
    if active_repo is not None:
        try:
            open_prs = active_repo.pr.list(state="open")
        except ForgeError as exc:
            note = f"forge state skipped ({exc})"
            active_repo = None

    pr_by_branch: dict[str, PullRequest] = {}
    for open_pr in open_prs:
        if open_pr.head_branch and open_pr.head_branch not in pr_by_branch:
            pr_by_branch[open_pr.head_branch] = open_pr

    issue_cache: dict[int, Issue | None] = {}
    seen_branches: set[str] = set()
    seen_pr_numbers: set[int] = set()
    rows: list[BoardRow] = []

    # 1. Local worktrees (skip main checkout when it stands on main).
    for wt in worktrees:
        if wt.is_main and wt.branch == "main":
            continue
        branch = wt.branch
        if branch:
            seen_branches.add(branch)
        open_match = pr_by_branch.get(branch) if branch else None
        merged_pr = (
            _merged_pr_for(active_repo, branch, wt.head)
            if open_match is None and active_repo is not None
            else None
        )
        effective_pr = open_match or merged_pr
        if effective_pr is not None:
            seen_pr_numbers.add(effective_pr.number)

        wt_label = _display_worktree(
            wt.path, main_root=main_root, home=home, is_main=wt.is_main
        )
        tree_text, dirty = _tree_column(
            main_root,
            tree_path=wt.path,
            branch=branch,
            target_ref=branch or wt.head,
            base_ref=base_ref,
        )
        owner = _resolve_owner(active_repo, branch, effective_pr, issue_cache)
        if open_match is not None and active_repo is not None:
            state, next_step = _classify_open_pr(
                active_repo,
                main_root,
                open_match,
                local_ref=branch or wt.head,
                remote_only=False,
            )
            pr_col = f"#{open_match.number}"
        elif merged_pr is not None:
            state = "merged"
            finish_target = wt.path.name if not wt.is_main else branch
            next_step = f"{prog} finish {finish_target}"
            pr_col = f"#{merged_pr.number}"
        elif active_repo is None:
            state = "offline"
            next_step = f"{prog} commit" if dirty else "-"
            pr_col = "-"
        else:
            state = "local only"
            next_step = f"{prog} commit" if dirty else f"{prog} submit"
            pr_col = "-"

        rows.append(
            BoardRow(
                branch=branch or "(detached)",
                worktree=wt_label,
                pr=pr_col,
                owner=owner,
                tree=tree_text,
                state=state,
                next_step=next_step,
            )
        )

    # 2. Local non-main branches without a checked-out worktree.
    for branch in local_branches:
        if branch in seen_branches:
            continue
        seen_branches.add(branch)
        sha = git.sha_of(main_root, branch)
        open_match = pr_by_branch.get(branch)
        merged_pr = (
            _merged_pr_for(active_repo, branch, sha)
            if open_match is None and active_repo is not None
            else None
        )
        effective_pr = open_match or merged_pr
        if effective_pr is not None:
            seen_pr_numbers.add(effective_pr.number)

        tree_text, _dirty = _tree_column(
            main_root,
            tree_path=None,
            branch=branch,
            target_ref=branch,
            base_ref=base_ref,
        )
        owner = _resolve_owner(active_repo, branch, effective_pr, issue_cache)
        if open_match is not None and active_repo is not None:
            state, next_step = _classify_open_pr(
                active_repo,
                main_root,
                open_match,
                local_ref=branch,
                remote_only=False,
            )
            pr_col = f"#{open_match.number}"
        elif merged_pr is not None:
            state = "merged"
            next_step = f"{prog} finish {branch}"
            pr_col = f"#{merged_pr.number}"
        elif active_repo is None:
            state = "offline"
            next_step = f"{prog} start {branch}"
            pr_col = "-"
        else:
            state = "local only"
            next_step = f"{prog} start {branch}"
            pr_col = "-"

        rows.append(
            BoardRow(
                branch=branch,
                worktree="(no worktree)",
                pr=pr_col,
                owner=owner,
                tree=tree_text,
                state=state,
                next_step=next_step,
            )
        )

    # 3. Open forge PRs not yet checked out locally.
    for open_pr in open_prs:
        if open_pr.number in seen_pr_numbers or active_repo is None:
            continue
        seen_pr_numbers.add(open_pr.number)
        branch = open_pr.head_branch or f"pr/{open_pr.number}"
        owner = _resolve_owner(active_repo, branch, open_pr, issue_cache)
        tree_text, _dirty = _tree_column(
            main_root,
            tree_path=None,
            branch="",
            target_ref="",
            base_ref=base_ref,
            is_fork=open_pr.is_fork,
        )
        state, next_step = _classify_open_pr(
            active_repo,
            main_root,
            open_pr,
            local_ref="",
            remote_only=True,
        )
        rows.append(
            BoardRow(
                branch=branch,
                worktree="(remote only)",
                pr=f"#{open_pr.number}",
                owner=owner,
                tree=tree_text,
                state=state,
                next_step=next_step,
            )
        )

    return tuple(rows), note


def render_board(rows: tuple[BoardRow, ...], *, note: str = "") -> str:
    """Format *rows* as one aligned table plus an optional offline note."""
    lines: list[str] = []
    if note:
        lines.append(f"  Note: {note}")
    if not rows:
        lines.append("  no active worktrees, feature branches, or open pull requests")
        return "\n".join(lines)
    headers = ("BRANCH", "WORKTREE", "PR", "OWNER", "TREE", "STATE", "NEXT")
    table = [
        headers,
        *(
            (
                row.branch,
                row.worktree,
                row.pr,
                row.owner,
                row.tree,
                row.state,
                row.next_step,
            )
            for row in rows
        ),
    ]
    widths = [max(len(col[i]) for col in table) for i in range(len(headers))]
    for entry in table:
        formatted = "  ".join(
            value.ljust(widths[idx]) if idx < len(widths) - 1 else value
            for idx, value in enumerate(entry)
        )
        lines.append(f"  {formatted}")
    return "\n".join(lines)


def status_board_flow(
    root: Path,
    *,
    repo: Repository | None = None,
    offline_note: str = "",
) -> tuple[BoardRow, ...]:
    """Collect and print the workspace status board; return the rows."""
    rows, note = collect_board(root, repo=repo, offline_note=offline_note)
    print(render_board(rows, note=note))
    return rows
