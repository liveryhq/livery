"""Where a branch's pull request stands, as one plain answer, and ``fm status``.

One read of the forge plus two local git probes, folded into a
[livery.workshop.Verdict][] that names the state and the exit code a
caller branches on. The run-watcher primitives (`follow`, `Pending`,
`JobWatch`, `Verdict`, and the exit codes) live in `livery.workshop`;
this module owns pull request classification, ``follow_pull_request``,
and the ``fm status`` verb.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import livery.footman as footman
import livery.workshop as workshop
from livery import git
from livery.footman import Failed, doc, fail, task
from livery.forge import (
    CombinedStatus,
    ForgeError,
    PullRequest,
    Repository,
    Run,
    classify_merge_refusal,
)
from livery.workshop import (
    DIAGNOSTICS_SERIES,
    EXIT_BEHIND,
    EXIT_CI_FAILED,
    EXIT_CLOSED,
    EXIT_CONFLICTS,
    EXIT_DISARMED,
    EXIT_STALLED,
    EXIT_TIMEOUT,
    EXIT_UNREACHABLE,
    STATUS_VERDICT,
    FollowTimedOut,
    ForgeUnreachable,
    JobWatch,
    Pending,
    Verdict,
    answer,
    follow,
    fork_context,
    governance_entries,
    pull_request_for,
    record_diagnostic,
    this_repository,
    workspace_root,
)

#: Green-and-armed polls the watch grants the server to merge before
#: probing for behind/conflicts and calling the evaluation lost.
#: Forge evidence (livery PR #35): github.com's auto-merge can take
#: over a minute after green, and three 15s polls declared it stalled
#: 25 seconds before the merge landed.
_MERGE_GRACE_POLLS = 8

#: A blocker ends the watch only after holding this many
#: consecutive polls (closed excepted): one-poll blips are races,
#: not verdicts.
_CONFIRM_POLLS = 2


def _deciding_runs(runs: tuple[Run, ...]) -> tuple[Run, ...]:
    """The runs that decide a commit: the newest run of each workflow at it."""
    newest: dict[str, Run] = {}
    for run in runs:
        held = newest.get(run.workflow)
        if held is None or run.id > held.id:
            newest[run.workflow] = run
    return tuple(newest.values())


def _failing_job(repo: Repository, head_sha: str) -> tuple[str, tuple[Run, ...]]:
    """The first failing job among the runs that decide *head_sha*, and those runs."""
    deciding = _deciding_runs(repo.checks.runs(head_sha=head_sha))
    for run in deciding:
        for job in repo.checks.jobs(run.id):
            if job.conclusion in ("failure", "cancelled"):
                tail = "" if run.conclusion else "; the run continues"
                return f"{run.workflow}: {job.name} ({job.conclusion}){tail}", deciding
        if run.conclusion in ("failure", "cancelled"):
            return f"{run.workflow} ({run.conclusion})", deciding
    return "", deciding


def _published_conflict(
    repo: Repository, root: Path, pr: PullRequest, status: CombinedStatus
) -> str:
    """The forge's own words for a pull request it cannot merge, or empty."""
    kind = workshop.forge_kind(root)
    if kind not in ("github", "gitlab"):
        return ""
    hold = repo.pr.merge_hold(pr.number)
    if hold in ("", "clean", "mergeable"):
        return ""
    classified = classify_merge_refusal(
        kind, "", combined=status, item_state=pr.state, merged=pr.merged, hold=hold
    )
    if classified.state != "conflict":
        return ""
    return f"{classified.message} (the forge reports {hold})"


def _head_of(
    repo: Repository, branch: str, *, pr_number: int = 0, head_repo: str = ""
) -> str:
    """The pull request's head for *branch* (or *pr_number*), or empty without one."""
    if pr_number:
        pr = repo.pr.get(pr_number)
    elif head_repo:
        pr = repo.pr.find_by_head(branch, head_repo=head_repo)
    else:
        pr = repo.pr.find_by_head(branch)
    return pr.head_sha if pr is not None else ""


def _probe_head(root: Path, pr: PullRequest, *, own: bool) -> str:
    """The git ref local probes check against ``origin/<base>``, or empty."""
    if own:
        return "HEAD"
    return git.sha_of(root, pr.head_sha) or git.sha_of(root, f"origin/{pr.head_branch}")


def _extension_verdict(repo: Repository, root: Path, pr: PullRequest) -> Verdict | None:
    """Ask listed extensions' ``status.verdict`` classifiers for *pr*."""
    if not (root / "workshop.toml").is_file():
        return None
    for contributor in answer(root, STATUS_VERDICT):
        verdict = contributor(repo, root, pr)
        if verdict is not None:
            return verdict
    return None


def classify(
    repo: Repository,
    branch: str,
    root: Path,
    *,
    grace_spent: bool = False,
    pr: PullRequest | None = None,
) -> Verdict:
    """One reading of the branch (or an explicit *pr*), named and coded.

    *grace_spent* is the watcher's signal that a green-and-armed pull
    request has already been given time to merge, so the local probes
    (behind, conflicts) may now decide between 10, 16, and 17. A
    single un-watched read never reports 16: the server may simply not
    have evaluated yet.
    """
    fork = fork_context(root)
    if pr is None:
        pr = pull_request_for(repo, root, branch)
    if pr is None:
        return Verdict("no-pr", 0, f"no pull request for {branch}")
    if pr.merged:
        return Verdict("merged", 0, f"PR #{pr.number} merged", pr.number)
    if pr.state == "closed":
        return Verdict(
            "closed",
            EXIT_CLOSED,
            f"PR #{pr.number} is closed unmerged; `{footman.prog()} submit`"
            " after reopening,"
            " or start over",
            pr.number,
        )
    standing, head = git.position(root)
    own = standing == branch
    local_head = head if own else ""
    if local_head and pr.head_sha != local_head:
        return Verdict(
            "in-flight",
            0,
            f"the forge still reports {pr.head_sha[:10]}; the local head"
            f" is {local_head[:10]}",
            pr.number,
        )
    status = repo.checks.status(pr.head_sha)
    state = status.state
    if state == "failure":
        failing, deciding = _failing_job(repo, pr.head_sha)
        if failing or not deciding:
            return Verdict(
                "ci-failed", EXIT_CI_FAILED, failing or "CI is red", pr.number
            )
        moving = any(run.status != "completed" for run in deciding)
        state = "pending" if moving else "success"
    if state == "none":
        if fork.base_remote != "origin":
            git.fetch(root, remote=fork.base_remote)
        else:
            git.fetch(root)
        probe = _probe_head(root, pr, own=own)
        conflicts = (
            (
                git.conflicts_with_base(
                    root, pr.base_branch, head=probe, remote=fork.base_remote
                )
                if fork.base_remote != "origin"
                else git.conflicts_with_base(root, pr.base_branch, head=probe)
            )
            if probe
            else False
        )
        if conflicts:
            return Verdict(
                "conflicts",
                EXIT_CONFLICTS,
                f"PR #{pr.number} conflicts with {pr.base_branch}, so the forge"
                " runs nothing for it",
                pr.number,
            )
        published = _published_conflict(repo, root, pr, status)
        if published:
            return Verdict(
                "conflicts",
                EXIT_CONFLICTS,
                f"PR #{pr.number} cannot merge into {pr.base_branch}, so the"
                f" forge runs nothing for it: {published}",
                pr.number,
            )
    if state in ("pending", "none"):
        contributed = _extension_verdict(repo, root, pr)
        if contributed is not None:
            return contributed
        return Verdict("in-flight", 0, f"CI {state} for {pr.head_sha[:10]}", pr.number)
    if fork.base_remote != "origin":
        git.fetch(root, remote=fork.base_remote)
    else:
        git.fetch(root)
    probe = _probe_head(root, pr, own=own)
    conflicts = (
        (
            git.conflicts_with_base(
                root, pr.base_branch, head=probe, remote=fork.base_remote
            )
            if fork.base_remote != "origin"
            else git.conflicts_with_base(root, pr.base_branch, head=probe)
        )
        if probe
        else False
    )
    if conflicts:
        return Verdict(
            "conflicts",
            EXIT_CONFLICTS,
            f"PR #{pr.number} conflicts with {pr.base_branch}",
            pr.number,
        )
    contributed = _extension_verdict(repo, root, pr)
    if contributed is not None:
        return contributed
    if not repo.pr.is_armed(pr.number):
        current = repo.pr.get(pr.number)
        if current is not None and current.merged:
            return Verdict("merged", 0, f"PR #{pr.number} merged", pr.number)
        behind = (
            (
                git.behind_base(
                    root, pr.base_branch, head=probe, remote=fork.base_remote
                )
                if fork.base_remote != "origin"
                else git.behind_base(root, pr.base_branch, head=probe)
            )
            if probe
            else 0
        )
        if behind:
            return Verdict(
                "disarmed",
                EXIT_DISARMED,
                f"PR #{pr.number} is green, parked unarmed, and {behind}"
                f" commit(s) behind {pr.base_branch}:"
                f" `{footman.prog()} rebase --merge`, then"
                f" `{footman.prog()} submit`, then merge",
                pr.number,
            )
        return Verdict(
            "disarmed",
            EXIT_DISARMED,
            f"PR #{pr.number} is green and parked unarmed; arm it with"
            f" `{footman.prog()} submit --armed`, or merge it with"
            f" `{footman.prog()} submit.merge`",
            pr.number,
        )
    if not grace_spent:
        return Verdict("in-flight", 0, "green and armed; awaiting the merge", pr.number)
    behind = (
        (
            git.behind_base(root, pr.base_branch, head=probe, remote=fork.base_remote)
            if fork.base_remote != "origin"
            else git.behind_base(root, pr.base_branch, head=probe)
        )
        if probe
        else 0
    )
    if behind > 0:
        return Verdict(
            "behind",
            EXIT_BEHIND,
            f"PR #{pr.number} is behind {pr.base_branch}, and protection"
            " blocks outdated branches",
            pr.number,
        )
    current = repo.pr.get(pr.number)
    if current is not None and current.merged:
        return Verdict("merged", 0, f"PR #{pr.number} merged", pr.number)
    outstanding = _approvals_outstanding(
        repo, pr.number, pr.base_branch, root, head=probe, base_remote=fork.base_remote
    )
    if outstanding is not None:
        return Verdict("awaiting-approvals", 0, outstanding, pr.number)
    return Verdict(
        "stalled",
        EXIT_STALLED,
        f"PR #{pr.number} is green and armed with no merge: the server lost"
        " the evaluation (or a required review is missing)",
        pr.number,
    )


def _approvals_outstanding(
    repo: Repository,
    number: int,
    base: str,
    root: Path,
    *,
    head: str = "HEAD",
    base_remote: str = "origin",
) -> str | None:
    """The awaiting-approvals message, or None when reviews are not it."""
    try:
        protection = repo.protection(base)
    except ForgeError:
        return None
    if protection is None or protection.required_approvals <= 0:
        return None
    try:
        reviews = repo.pr.reviews(number)
        details = repo.pr.get(number)
    except ForgeError:
        return None
    approved = {r.author for r in reviews if r.state == "approved"}
    needed = protection.required_approvals - len(approved)
    if needed <= 0:
        return None
    author = details.author if details is not None else ""
    eligible = (
        _eligible_reviewers(root, base, head=head, base_remote=base_remote)
        - approved
        - {author}
    )
    who = ", ".join(sorted(eligible)) if eligible else "the declared owners"
    plural = "approval" if needed == 1 else "approvals"
    return (
        f"green and armed, awaiting {needed} {plural}: {who} can give"
        " them. The arm survives, so the last approval merges it with"
        " nothing to re-run."
    )


def _eligible_reviewers(
    root: Path, base: str, *, head: str = "HEAD", base_remote: str = "origin"
) -> set[str]:
    """Owners of the touched paths, from the package declarations."""
    if not head:
        return set()
    try:
        touched = git.run(
            root, "diff", "--name-only", f"{base_remote}/{base}...{head}"
        ).splitlines()
        owners: set[str] = set()
        for entry in governance_entries(root):
            prefix = entry.path.strip("/")
            if any(name.startswith(prefix) for name in touched if name):
                owners.update(owner for owner in entry.owners if "/" not in owner)
        return owners
    except Exception:
        return set()


def follow_pull_request(
    repo: Repository,
    branch: str,
    root: Path,
    *,
    pr_number: int = 0,
    interval: float = 15,
    timeout: float = 1800,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> Verdict:
    """Watch until a terminal verdict, or raise SystemExit with its code."""
    head_repo = fork_context(root).fork_owner
    green_polls = 0
    confirm_streak = 0
    last_state = ""
    last_verdict: Verdict | None = None
    jobs = JobWatch()

    def read() -> Verdict | Pending:
        nonlocal green_polls, confirm_streak, last_state, last_verdict
        grace_spent = green_polls >= _MERGE_GRACE_POLLS
        current_pr = repo.pr.get(pr_number) if pr_number else None
        active_branch = current_pr.head_branch if current_pr is not None else branch
        verdict = classify(
            repo, active_branch, root, grace_spent=grace_spent, pr=current_pr
        )
        head_sha = verdict.watch_sha or (
            current_pr.head_sha
            if current_pr is not None
            else _head_of(repo, active_branch, pr_number=pr_number, head_repo=head_repo)
        )
        jobs.report(repo, head_sha)
        last_verdict = verdict
        changed = verdict.state != last_state
        last_state = verdict.state
        if changed:
            confirm_streak = 0
        line = f"{jobs.stamp()}{verdict.state}: {verdict.detail}"
        if verdict.state in ("merged", "awaiting-approvals"):
            if changed:
                print(line)
            return verdict
        if verdict.exit_code:
            confirm_streak += 1
            if verdict.state == "closed" or confirm_streak >= _CONFIRM_POLLS:
                if changed:
                    print(line)
                return verdict
            return Pending(line, key=verdict.state)
        if verdict.state == "in-flight" and verdict.detail.startswith("green"):
            green_polls += 1
        else:
            green_polls = 0
        return Pending(line, key=verdict.state)

    try:
        verdict = follow(
            repo,
            read,
            subject=lambda: _pull_request_words(
                repo, branch, pr_number=pr_number, head_repo=head_repo
            ),
            interval=interval,
            timeout=timeout,
            quiet=None,
            clock=clock,
            sleep=sleep,
        )
    except ForgeUnreachable as exc:
        print(exc.line)
        raise SystemExit(EXIT_UNREACHABLE) from None
    except FollowTimedOut:
        print(f"  still in flight after {timeout:.0f}s")
        if last_verdict is not None:
            _record_ending(repo, last_verdict, branch, root)
        raise SystemExit(EXIT_TIMEOUT) from None
    if verdict.exit_code:
        _record_ending(repo, verdict, branch, root)
        raise SystemExit(verdict.exit_code)
    return verdict


def _pull_request_words(
    repo: Repository, branch: str, *, pr_number: int = 0, head_repo: str = ""
) -> str:
    """The pull request to look at, or the branch when the forge cannot say."""
    try:
        if pr_number:
            pr = repo.pr.get(pr_number)
        elif head_repo:
            pr = repo.pr.find_by_head(branch, state="all", head_repo=head_repo)
        else:
            pr = repo.pr.find_by_head(branch, state="all")
    except ForgeError:
        pr = None
    if pr is None:
        what = f"PR #{pr_number}" if pr_number else f"the pull request for {branch}"
        return f"{what} could not be read"
    return f"the pull request: PR #{pr.number} {pr.url}"


def _record_ending(repo: Repository, verdict: Verdict, branch: str, root: Path) -> None:
    """Write the diagnostic bundle for a non-merged ending; best effort."""
    name, why = record_diagnostic(root, repo, verdict, branch=branch)
    if name:
        print(
            f"  diagnostics: {name} on {DIAGNOSTICS_SERIES.ref}"
            f" (`{footman.prog()} store.show {DIAGNOSTICS_SERIES.name} --row={name}`)"
        )
    else:
        print(f"  diagnostics: not recorded ({why})")


def status_flow(repo: Repository, root: Path, *, pr: PullRequest | None = None) -> int:
    """Print where the branch (or *pr*) stands; return that state's exit code."""
    branch = pr.head_branch if pr is not None else git.current_branch(root)
    verdict = classify(repo, branch, root, pr=pr)
    print(f"  {verdict.state}: {verdict.detail}")
    return verdict.exit_code


PullRef = Annotated[
    str,
    doc("pull request number (optional leading #); the current branch's PR when empty"),
]


@task(effect="query")
def status(
    pr: PullRef = "",
    all: Annotated[
        bool, doc("show all worktrees, local branches, and open pull requests")
    ] = False,
    watch: Annotated[bool, doc("follow until it lands or needs a person")] = False,
    workflow: Annotated[bool, doc("the reserved workflows instead")] = False,
    interval: Annotated[int, doc("watch poll seconds")] = 15,
    timeout: Annotated[int, doc("watch deadline seconds")] = 1800,
) -> None:
    """Say where the branch's pull request (or the whole workspace) stands.

    On a feature branch (or with ``--pr=<N>``), reports that pull request's
    single verdict and exits with its stable code (0 covers merged, in
    flight, and no pull request). On ``main`` with no flags, or whenever
    ``--all`` is passed, renders a read-only overview of every local
    worktree, local feature branch, and open forge pull request (degrading
    cleanly offline when the forge cannot be reached). ``--watch`` follows
    until the pull request lands or a person is needed. ``--workflow``
    reads the reserved workflows instead.
    """
    if pr and workflow:
        fail("name a pull request or --workflow, not both")
    if all and (pr or workflow or watch):
        fail("--all cannot be combined with --pr, --workflow, or --watch")
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    on_main_bare = (
        not pr and not workflow and not watch and (git.current_branch(root) == "main")
    )
    if all or on_main_bare:
        from livery.extensions.workflow._board import status_board_flow

        repo: Repository | None = None
        offline_note = ""
        try:
            repo = this_repository(root)
        except (ForgeError, Failed) as exc:
            offline_note = f"forge state skipped ({exc})"
        status_board_flow(root, repo=repo, offline_note=offline_note)
        return
    repo = this_repository(root)
    if workflow:
        from livery.extensions.workflow._workflow_state import workflow_states
        from livery.extensions.workflow._workflow_tasks import render_workflows

        render_workflows(workflow_states(repo, root))
        return
    from livery.extensions.workflow._submit import pull_request_named

    target = pull_request_named(repo, root, pr, allow_closed=True) if pr else None
    if watch:
        follow_pull_request(
            repo,
            target.head_branch if target is not None else git.current_branch(root),
            root,
            pr_number=target.number if target is not None else 0,
            interval=interval,
            timeout=timeout,
        )
        return
    code = status_flow(repo, root, pr=target)
    if code:
        raise SystemExit(code)
