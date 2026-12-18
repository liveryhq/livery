"""The ``issue`` family and issue-linked ``start`` / ``submit`` overrides.

Mounted through the ``livery.extensions.issues`` entry point while a
workspace lists ``issues`` in ``[workspace] extensions``.

``issue.create``, ``issue.list``, ``issue.show``, ``issue.search``,
``issue.update``, and ``issue.comment`` manage the shared work pool.
``issue.stop`` is ``start``'s inverse for an issue: unassign, clean up
local state, and leave the remote branch as the pool's copy.
``issue.close`` closes the issue, removes its branch unless an open pull
request heads it, and records where the work got to. ``issue.reopen``
reopens a closed issue and assigns it.

``start`` and ``submit`` override the base workshop tasks via
``@task(override=True)`` and ``@submit.default(override=True)``, handling
issue lookup/filing/assignment and ``Closes #N`` resolution while calling
through to ``inherited()`` for branch creation and PR submission.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

import livery.footman as footman
from livery import git
from livery.extensions.issues._core import (
    _KINDS,
    _issue_kind,
    _slug,
    assignee_limit,
    branch_issue,
    branch_name,
    parse_ref,
    resolve_closes,
    with_closes,
    worktree_path,
)
from livery.footman import Arg, ask, doc, fail, group, inherited, suggest
from livery.forge import ForgeError, Issue, Repository
from livery.workshop import (
    EVERY_RUNNER_LABEL,
    this_forge,
    this_repository,
    workspace_root,
)

_BRANCH_RE = re.compile(rf"^(?:{'|'.join(_KINDS)})/(\d+)-")
_PLAIN_BRANCH_RE = re.compile(rf"^({'|'.join(_KINDS)})/([a-z0-9][a-z0-9-]*)$")


def _ci_automerge() -> bool:
    """Resolve ``ci_automerge`` lazily so capture never imports ``_submit``."""
    from livery.extensions.workflow import ci_automerge

    return ci_automerge()


issue = group("issue", help="Issues: the shared work pool")
submit = group(
    "submit", help="Gate, push, open-or-reuse the PR, arm, and watch it land"
)


def _workspace() -> Path:
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    return root


def _repo(root: Path) -> Repository:
    return this_repository(root)


def _open_numbers() -> list[str]:
    """Completion: the open issue numbers; never raises.

    Offline, token-less, or outside a repo must cost the
    suggestions, never the command.
    """
    try:
        root = _workspace()
        return [str(row.number) for row in _repo(root).issue.list(state="open")]
    except Exception:
        return []


def _find_branch(root: Path, number: int, *, ask_origin: bool = True) -> str:
    """Find the issue's branch from the local listing, then origin's.

    With *ask_origin* false, origin's branches are the remote-tracking
    refs the last fetch left: no network and no wait, for a caller that
    only names the branch.
    """
    needle = f"/{number}-"
    for name in git.local_branches(root, ""):
        if _BRANCH_RE.match(name) and needle in name:
            return name
    remote = (
        git.remote_branches(root, "") if ask_origin else git.tracking_branches(root, "")
    )
    for name in remote:
        if _BRANCH_RE.match(name) and needle in name:
            return name
    return ""


def _issue_for(repo: Repository, ref: str, *, type: str, body: str) -> Issue:
    """Return the issue *ref* names, or file the one a quoted title spells."""
    number, title = parse_ref(ref)
    if number:
        found = repo.issue.get(number)
        if found is None:
            fail(f"issue #{number} does not exist in this repository")
        return found
    try:
        work = repo.issue.create(title, body=body, labels=(f"kind/{type or 'feat'}",))
    except ForgeError:
        work = repo.issue.create(title, body=body)
        print("  Note: the kind label was refused; filed without it")
    print(f"  filed #{work.number}: {work.title}")
    return work


def _me(repo: Repository) -> str:
    del repo
    try:
        root = workspace_root()
        return this_forge(root).whoami() if root is not None else ""
    except Exception:
        return ""


def _assign(root: Path, repo: Repository, work: Issue) -> None:
    """Put the caller on the issue; at the limit or a refusal, warn and go on."""
    me = _me(repo)
    limit = assignee_limit(root)
    if me not in work.assignees and len(work.assignees) >= limit:
        listed = ", ".join(work.assignees)
        print(
            f"  Warning: #{work.number} is assigned to {listed} and the"
            f" workspace's assignee limit is {limit}, so you will not be"
            " listed as working on it until something lands. Coordinate"
            " with them; `[issues] assignees` in workshop.toml raises the"
            " limit if this issue takes more people."
        )
        return
    try:
        if me and me not in work.assignees:
            repo.issue.assign(work.number, me)
    except ForgeError as error:
        print(
            f"  Note: could not assign the issue ({error}); others"
            " will not see you working on it, so communicate."
        )


def _remove_local(root: Path, branch: str) -> list[str]:
    """Remove the branch's worktree and local branch; return what was removed."""
    from livery.extensions.workflow import worktree_for

    removed: list[str] = []
    tree = worktree_for(root, branch)
    if tree:
        git.run(root, "worktree", "remove", "--force", tree)
        print(f"  removed worktree {tree}")
        removed.append("the worktree")
    elif git.current_branch(root) == branch:
        git.switch(root, "main")
    if git.local_branch_exists(root, branch):
        git.delete_branch(root, branch)
        removed.append("the local branch")
    return removed


def _held_by_pull_request(repo: Repository, root: Path, branch: str) -> str:
    """Return why a close keeps *branch* and its worktree, or ``""``."""
    from livery.extensions.workflow import worktree_for

    what = f"{branch} and its worktree" if worktree_for(root, branch) else branch
    try:
        pull = repo.pr.find_by_head(branch)
    except ForgeError as error:
        return (
            f"kept {what}: the forge could not say whether a PR is open"
            f" from it ({error}); ask again when it answers"
        )
    if pull is None or pull.state != "open":
        return ""
    return f"kept {what}: PR #{pull.number} is open from it; merge or close it first"


def _close_with_record(
    repo: Repository, number: int, reason: str, message: str, where: str
) -> None:
    """Comment why the issue ended and where its branch went, then close it."""
    note = f"closed: {reason}"
    if message:
        note += f"\n\n{message}"
    if where:
        note += f"\n\n{where}"
    repo.issue.comment(number, note)
    repo.issue.close(number)
    print(f"  closed #{number}: {reason}")


@issue.default(effect="query")
def issue_default() -> None:
    """List the open issues (the bare ``fm issue``)."""
    issue_list()


@issue.task(name="list", effect="query")
def issue_list() -> None:
    """The open issues: number, title, who is on them."""
    root = _workspace()
    rows = _repo(root).issue.list(state="open")
    if not rows:
        print("  no open issues")
        return
    for row in rows:
        holders = f"  ({', '.join(row.assignees)})" if row.assignees else ""
        print(f"  #{row.number}  {row.title}{holders}")


@issue.task(name="show", effect="query")
def issue_show(
    ref: Annotated[Arg[str], ask(), suggest(_open_numbers, strict=False)] = "",
) -> None:
    """One issue in full: title, state, who is on it, the body, and its thread.

    The body is the work order and the thread its continuation, so
    both print verbatim. The pull request on the issue's branch is
    named when one is open, since that is where the work stands. The
    branch is looked up among the local branches and the
    remote-tracking refs, so the verb asks no remote of git; a lookup
    git cannot answer is named in one line, and the body and the
    thread still print.
    """
    root = _workspace()
    number, _ = parse_ref(ref)
    if not number:
        fail(f"issue.show takes an issue number; {ref!r} is not one")
    repo = _repo(root)
    found = repo.issue.get(number)
    if found is None:
        fail(f"no issue #{number} on the forge")
    holders = f"  ({', '.join(found.assignees)})" if found.assignees else ""
    labels = f"  [{', '.join(found.labels)}]" if found.labels else ""
    print(f"  #{found.number}  {found.title}{holders}{labels}")
    print(f"  {found.state}  {found.url}".rstrip())
    try:
        branch = _find_branch(root, number, ask_origin=False)
    except git.GitError as error:
        print(f"  the issue's branch could not be looked up: {error}")
        branch = ""
    pull = repo.pr.find_by_head(branch) if branch else None
    if pull is not None and pull.state == "open":
        print(f"  open PR #{pull.number} on {branch}: {pull.title}")
    if found.body.strip():
        print()
        print(found.body.rstrip("\n"))
    for comment in repo.issue.comments(number):
        when = f" {comment.created_at}" if comment.created_at else ""
        print()
        print(f"  --- {comment.author}{when}")
        print(comment.body.rstrip("\n"))


@issue.task(name="search", effect="query")
def issue_search(text: Arg[str] = "") -> None:
    """The open issues whose title or body contains *text*."""
    if not text:
        fail(f"name the text to search for: `{footman.prog()} issue.search watcher`")
    root = _workspace()
    for row in _repo(root).issue.search(text):
        print(f"  #{row.number}  {row.title}")


@issue.task(name="create")
def issue_create(
    title: Arg[str] = "",
    type: Annotated[str, doc("kind label: feat, fix, chore, docs, refactor")] = "feat",
    body: Annotated[str, doc("the issue body, readable by an outsider")] = "",
) -> None:
    """File a new issue; ``start`` with a title files and starts.

    The kind label is best-effort: a forge or token that refuses
    labels costs the label, never the issue. Every filed issue
    should carry a body an outsider can read; correct one later
    with ``issue.update``.
    """
    if not title:
        fail(f'name the issue: `{footman.prog()} issue.create "fix the flaky watch"`')
    root = _workspace()
    repo = _repo(root)
    if type not in _KINDS:
        fail(f"unknown type {type!r}: one of {', '.join(_KINDS)}")
    try:
        created = repo.issue.create(title, body=body, labels=(f"kind/{type}",))
    except ForgeError:
        created = repo.issue.create(title, body=body)
        print("  Note: the kind label was refused; the issue is filed without it")
    print(f"  filed #{created.number}: {created.title}")
    if created.url:
        print(f"  {created.url}")


@issue.task(name="update")
def issue_update(
    number: Arg[int] = 0,
    title: Annotated[str, doc("the corrected title (empty keeps it)")] = "",
    body: Annotated[str, doc("the corrected body (empty keeps it)")] = "",
) -> None:
    """Rewrite an issue's title, body, or both.

    Only the provided fields change; clearing a text to empty is not
    part of the contract. The issue is read first, so a wrong number
    refuses by name instead of writing nowhere.
    """
    if not number:
        fail(f"name the issue: `{footman.prog()} issue.update 123 --body=...`")
    if not title and not body:
        fail("nothing to change: pass --title, --body, or both")
    root = _workspace()
    repo = _repo(root)
    found = repo.issue.get(number)
    if found is None:
        fail(f"issue #{number} does not exist in this repository")
    repo.issue.update(number, title=title, body=body)
    changed = ", ".join(
        name for name, value in (("title", title), ("body", body)) if value
    )
    print(f"  #{number}: {changed} updated")


@issue.task(name="comment")
def issue_comment(
    number: Arg[int] = 0,
    body: Annotated[str, doc("what to add to the issue's thread")] = "",
) -> None:
    """Add to an issue's thread, leaving its body alone.

    The body is the work order and the thread its continuation, so a
    ruling, a measurement or a change of direction goes here rather
    than into a rewrite of the body, which would replace the
    specification a reader opens the issue for. The issue is read
    first, so a wrong number refuses by name instead of writing
    nowhere.
    """
    if not number:
        fail(f"name the issue: `{footman.prog()} issue.comment 123 --body=...`")
    if not body:
        fail("nothing to say: pass --body with the text for the thread")
    root = _workspace()
    repo = _repo(root)
    found = repo.issue.get(number)
    if found is None:
        fail(f"issue #{number} does not exist in this repository")
    repo.issue.comment(number, body)
    print(f"  #{number}: added to the thread")


@issue.task(name="stop")
def issue_stop(
    ref: Annotated[Arg[str], ask(), suggest(_open_numbers, strict=False)] = "",
    discard: Annotated[bool, doc("destroy work that exists nowhere else")] = False,
) -> None:
    """Stop working on an issue: unassign, clean up the local state.

    The remote branch is never touched; while the issue is open it
    stays the pool's copy. Work that exists nowhere else is never
    destroyed without ``--discard``, and the refusal names what it
    found: a delta the remote is missing, a remote gone while the
    issue is open (exceptional), or an issue already closed.
    """
    root = _workspace()
    repo = _repo(root)
    number = 0
    if ref:
        number, _title = parse_ref(ref)
        if not number:
            fail("issue.stop takes a number; a title names nothing to stop")
    else:
        match = _BRANCH_RE.match(git.current_branch(root))
        if match is None:
            fail(
                "not on an issue branch: name the issue"
                f" (`{footman.prog()} issue.stop 123`) or run it from the branch."
            )
        number = int(match.group(1))
    branch = _find_branch(root, number)
    if not branch:
        fail(f"no branch for issue #{number} exists locally or on the remote")

    from livery.extensions.workflow import merged_pull_request, only_local_work

    work = repo.issue.get(number)
    state = work.state if work is not None else "unknown"
    remote_exists = branch in git.remote_branches(root, "")
    merged_head = ""
    try:
        landed = merged_pull_request(repo, root, branch)
        merged_head = landed.head_sha if landed is not None else ""
    except ForgeError:
        merged_head = ""
    only_local = (
        only_local_work(root, branch, merged_head=merged_head)
        if git.local_branch_exists(root, branch)
        else ""
    )
    if only_local and not discard:
        if state == "closed":
            fail(
                f"issue #{number} is already closed, but this branch holds"
                f" {only_local} that exists nowhere else. Push it somewhere"
                " it matters, or pass --discard to destroy it."
            )
        if not remote_exists:
            fail(
                f"the remote branch for issue #{number} is gone while the"
                f" issue is still open, and this branch holds {only_local}."
                " That is not a state stop creates; someone removed the"
                " branch. Push the branch back, or pass --discard to"
                " destroy the local work."
            )
        fail(
            f"this branch holds {only_local} that the remote branch does"
            " not. Push first (`git push`), or pass --discard to destroy"
            " the delta; the remote branch stays as the pool's copy."
        )

    if work is not None and state == "open":
        try:
            repo.issue.unassign(number)
            print(f"  unassigned you from #{number}")
        except ForgeError as error:
            print(f"  Note: could not unassign ({error}); continuing")

    removed = _remove_local(root, branch)
    what = " and ".join(removed) if removed else "nothing local to remove"
    print(f"  stopped #{number}: {what}; the remote branch stays")


@issue.task(name="close", interactive=True)
def issue_close(
    ref: Annotated[Arg[str], ask(), suggest(_open_numbers, strict=False)] = "",
    reason: Annotated[str, doc("why: done, wontfix, duplicate, stale, ...")] = "",
    message: Annotated[str, doc("free-text detail for the close comment")] = "",
    keep_branch: Annotated[bool, doc("retain the local and remote branch")] = False,
    discard: Annotated[bool, doc("destroy work that exists nowhere else")] = False,
) -> None:
    """Close the issue itself, and remove the branch it was worked on.

    An open pull request from the issue's branch keeps the branch and
    its worktree: deleting the head branch makes the forge close the
    pull request unmerged, and the branch may carry work for another
    issue. The close then ends the issue alone and names the pull
    request, to be merged or closed first. A forge that cannot say
    whether such a pull request is open keeps them too, and the line
    names the forge's error. A pull request that already merged means
    the work landed, the supplied reason no longer applies, and the
    close becomes cleanup: "issue already resolved". Otherwise the
    worktree, the local branch, and the remote branch are removed by
    default, with the removed head sha recorded in the close comment;
    ``--keep-branch`` retains them.
    """
    if not ref:
        fail(
            "name the issue to close:"
            f" `{footman.prog()} issue.close 123 --reason=wontfix`"
        )
    if not reason:
        fail(
            "closing needs a --reason (done, wontfix, duplicate, stale,"
            " ...): the pool reads why the work ended."
        )
    root = _workspace()
    repo = _repo(root)
    number, _title = parse_ref(ref)
    if not number:
        fail("issue.close takes a number; a title names nothing to close")
    work = repo.issue.get(number)
    if work is None:
        fail(f"issue #{number} does not exist in this repository")

    git.fetch(root)
    branch = _find_branch(root, number)
    tip = git.any_head(root, branch) if branch else ""

    held = _held_by_pull_request(repo, root, branch) if branch else ""
    if held:
        print(f"  {held}")
        _close_with_record(repo, number, reason, message, held)
        return

    from livery.extensions.workflow import merged_pull_request, only_local_work

    try:
        landed = merged_pull_request(repo, root, branch) if branch else None
    except ForgeError as error:
        fail(
            f"the forge could not say whether {branch}'s pull request merged"
            f" ({error}); nothing was removed and #{number} stays open."
            " Run the close again when the forge answers."
        )
    merged = landed is not None
    only_local = (
        only_local_work(root, branch, merged_head=landed.head_sha if landed else "")
        if branch and git.local_branch_exists(root, branch)
        else ""
    )

    if merged:
        if reason:
            print("  Note: the PR merged, so the supplied reason does not apply")
        if git.local_branch_exists(root, branch):
            if only_local and not discard:
                print(
                    f"  kept {branch}: it holds {only_local}; pass --discard"
                    " to remove it"
                )
            else:
                _remove_local(root, branch)
        if work.state == "open":
            repo.issue.comment(number, "closed: resolved by the merged PR")
            repo.issue.close(number)
        print("  issue already resolved, nothing left to do")
        return

    if only_local and not discard and not keep_branch:
        fail(
            f"the branch for #{number} holds {only_local} that exists"
            " nowhere else, and close removes branches by default. Pass"
            " --keep-branch to retain them, or --discard to destroy the"
            " work with the issue."
        )

    removed_sha = ""
    if branch and not keep_branch:
        removed_sha = tip
        _remove_local(root, branch)
        if branch in git.remote_branches(root, ""):
            git.run(root, "push", "origin", "--delete", branch)
            print(f"  removed the remote branch {branch}")

    where = f"removed branch {branch} at {removed_sha}" if removed_sha else ""
    _close_with_record(repo, number, reason, message, where)


@issue.task(name="reopen")
def issue_reopen(
    ref: Annotated[Arg[str], ask()] = "",
) -> None:
    """Reopen a closed issue and put yourself on it, as start does.

    For an issue a merge closed before its work was done (a branch
    that carried a plan or a pinning test under the issue's number).
    Reopening an open issue is a no-op, and the assignment follows
    start's rules: the workspace's limit and a refused write warn
    and go on.
    """
    if not ref:
        fail(f"name the issue to reopen: `{footman.prog()} issue.reopen 123`")
    root = _workspace()
    repo = _repo(root)
    number, _title = parse_ref(ref)
    if not number:
        fail("issue.reopen takes a number; a title names nothing to reopen")
    work = repo.issue.get(number)
    if work is None:
        fail(f"issue #{number} does not exist in this repository")
    if work.state == "open":
        print(f"  #{number} is already open")
    else:
        repo.issue.reopen(number)
        print(f"  reopened #{number}: {work.title}")
    _assign(root, repo, work)


@footman.task(interactive=True, serial=True, override=True)
def start(
    ref: Annotated[Arg[str], ask(), suggest(_open_numbers, strict=False)] = "",
    type: Annotated[str, doc("kind override: feat, fix, chore, docs, refactor")] = "",
    from_: Annotated[
        str,
        doc("start on this pushed, unmerged branch instead of main; submit targets it"),
    ] = "",
    body: Annotated[str, doc("the issue body when the title form files one")] = "",
    wip: Annotated[
        bool, doc("park the dirty tree as a commit and reuse this checkout")
    ] = False,
    worktree: Annotated[bool, doc("open the work in a linked worktree")] = True,
    agent: Annotated[
        str, doc("hand the work to a coding agent (implies a worktree)")
    ] = "",
    prompt: Annotated[
        str, doc("an initial prompt appended to the agent's briefing")
    ] = "",
    open: Annotated[str, doc("how to open a worktree: shell, code, or none")] = "",
) -> None:
    """Start work: an issue by number, a title that files one, or a plain branch.

    REF is an issue number (a leading ``#`` is accepted), a quoted
    title, which files the issue first, or ``<kind>/<slug>`` (``docs/
    the-plan``) for a branch that belongs to no issue: a note, a small
    fix. An issue is assigned, and assignment is documentation: at the
    workspace's assignee limit, or when the forge refuses the write,
    the start proceeds with a warning that others will not see you on
    the issue. An issue's branch is ``<kind>/<number>-<slug>`` and
    ``fm submit`` closes the issue on merge; a plain branch is named
    as given and closes nothing. Branch creation, worktree setup, and
    agent launch delegate through ``inherited()`` to the base ``start``
    task.
    """
    if not ref:
        fail(
            f"name what to start: an issue number (`{footman.prog()} start 123`),"
            f" a pull request (`{footman.prog()} start pr/123`),"
            f' a quoted title (`{footman.prog()} start "fix the flaky watch"`), or'
            f" a branch (`{footman.prog()} start docs/the-plan`)"
        )
    if type and type not in _KINDS:
        fail(f"unknown type {type!r}: one of {', '.join(_KINDS)}")
    from livery.extensions.workflow import parse_pr_ref, start_context
    from livery.workshop import forge_kind

    pr_number = parse_pr_ref(ref)
    if pr_number is not None:
        if type:
            fail(f"--type cannot be combined with pull request reference {ref!r}")
        if body:
            fail(f"--body cannot be combined with pull request reference {ref!r}")
        inherited()(
            ref=ref,
            from_=from_,
            wip=wip,
            worktree=worktree,
            agent=agent,
            prompt=prompt,
            open=open,
        )
        return
    plain = _PLAIN_BRANCH_RE.match(ref)
    if plain is None and "/" in ref and " " not in ref:
        fail(
            f"{ref!r} is not a branch this verb starts: spell it"
            f" `<kind>/<slug>` with a kind of {', '.join(_KINDS)} and a"
            " lowercase slug (`docs/the-plan`), or `pr/<N>` / `!<N>`"
        )

    if plain is not None:
        with start_context(started=f"{ref} (no issue; submit closes nothing)"):
            inherited()(
                ref=ref,
                from_=from_,
                wip=wip,
                worktree=worktree,
                agent=agent,
                prompt=prompt,
                open=open,
            )
        return
    root = _workspace()
    repo = _repo(root)
    number, _title = parse_ref(ref)
    if (
        number
        and forge_kind(root) != "gitlab"
        and repo.issue.get(number) is None
        and repo.pr.get(number) is not None
    ):
        if type:
            fail(f"--type cannot be combined with pull request #{number}")
        if body:
            fail(f"--body cannot be combined with pull request #{number}")
        inherited()(
            ref=f"pr/{number}",
            from_=from_,
            wip=wip,
            worktree=worktree,
            agent=agent,
            prompt=prompt,
            open=open,
        )
        return
    work = _issue_for(repo, ref, type=type, body=body)
    _assign(root, repo, work)
    kind = _issue_kind(work.labels, type)
    branch = branch_name(kind, work.number, work.title)
    wt_name = f"{work.number}-{_slug(work.title)}"
    briefing = f"Work on issue #{work.number}: {work.title}\n\n{work.body}"
    with start_context(
        worktree_name=wt_name,
        briefing=briefing,
        started=branch,
        display_ref=ref,
    ):
        inherited()(
            ref=branch,
            from_=from_,
            wip=wip,
            worktree=worktree,
            agent=agent,
            prompt=prompt,
            open=open,
        )


def _default_submit_timeout() -> int:
    from livery.extensions.workflow import default_submit_timeout

    return default_submit_timeout()


@submit.default(serial=True, override=True)
def submit_default(
    title: Annotated[str, doc("PR title; defaults to HEAD's subject")] = "",
    body: Annotated[str, doc("PR body; defaults to HEAD's body")] = "",
    base: Annotated[str, doc("target branch")] = "main",
    closes: Annotated[int, doc("issue to close on merge; 0 = from branch name")] = 0,
    close: Annotated[bool, doc("close the branch's issue on merge")] = True,
    armed: Annotated[
        bool,
        footman.env("WORKSHOP_AUTOMERGE"),
        footman.default(_ci_automerge),
        doc("arm auto-merge (ladder: flag, WORKSHOP_AUTOMERGE, [ci] automerge)"),
    ] = False,
    urgent: Annotated[
        bool,
        doc(
            "queue with urgent priority ahead of normal FIFO"
            " (requires --armed and queue)"
        ),
    ] = False,
    local_check: Annotated[
        bool, doc(f"run `{footman.prog()} check` locally before pushing")
    ] = True,
    fix: Annotated[bool, doc("heal mechanical gate findings, fold into HEAD")] = False,
    force: Annotated[
        bool, doc("force-push with a lease after a deliberate history rewrite")
    ] = False,
    every_runner: Annotated[
        bool,
        doc(
            f"label the PR {EVERY_RUNNER_LABEL} so the gate runs every runner: for"
            " a change only another platform reaches while the pull request's"
            " legs run on fewer"
        ),
    ] = False,
    sync_pr: Annotated[
        bool,
        doc("update an existing open PR's title and body from HEAD"),
    ] = False,
    follow: Annotated[bool, doc("watch until it lands or says what stopped it")] = True,
    interval: Annotated[int, doc("watch poll seconds")] = 15,
    timeout: Annotated[
        int,
        footman.default(_default_submit_timeout),
        doc("watch deadline seconds (3600 with queue, 1800 otherwise)"),
    ] = 1800,
) -> None:
    """Gate, push, open-or-reuse the PR, link its issue, arm, and watch it land.

    Wraps base ``submit`` via ``inherited()`` to resolve the linked issue from
    ``--closes`` or the ``<kind>/<number>-<slug>`` branch name and append
    ``Closes #<number>`` to the pull request body. ``--no-close`` submits
    without the close footer, for a branch that carries preparatory work on
    an issue the merge must leave open.
    """

    def _attach_closes(repo: Repository, branch: str, current_body: str) -> str:
        if not close:
            print("  closes nothing (--no-close): the branch's issue stays open")
            return current_body
        linked = resolve_closes(repo, branch, closes)
        if linked is None:
            return current_body
        print(f"  Closes #{linked} on merge")
        return with_closes(current_body, linked)

    from livery.extensions.workflow import submit_body_context

    with submit_body_context(_attach_closes):
        inherited()(
            title=title,
            body=body,
            base=base,
            armed=armed,
            urgent=urgent,
            local_check=local_check,
            fix=fix,
            force=force,
            every_runner=every_runner,
            sync_pr=sync_pr,
            follow=follow,
            interval=interval,
            timeout=timeout,
        )


__all__ = [
    "assignee_limit",
    "branch_issue",
    "branch_name",
    "issue",
    "issue_close",
    "issue_comment",
    "issue_create",
    "issue_default",
    "issue_list",
    "issue_reopen",
    "issue_search",
    "issue_show",
    "issue_stop",
    "issue_update",
    "parse_ref",
    "resolve_closes",
    "start",
    "submit",
    "submit_default",
    "with_closes",
    "worktree_path",
]
