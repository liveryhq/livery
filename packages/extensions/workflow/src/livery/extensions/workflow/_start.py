"""Branch start and cleanup verbs: ``start`` and ``finish``.

``start`` opens a feature branch ``<kind>/<slug>`` from a fetched
``origin/main`` (or a pushed, unmerged parent with ``--from``), in a
linked worktree under the runner's data directory by default.
``finish`` is its inverse for work whose pull request has already
merged.

Extensions such as ``issues`` override ``start`` via
``@task(override=True)`` and call through to this task using
[livery.footman.inherited][] inside a [livery.extensions.workflow.start_context][]
to customize the worktree name, agent briefing, and display strings.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
import tomllib
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import livery.footman as footman
import livery.toolroom.tools as tools
from livery import git
from livery.extensions.workflow._submit import worktree_for
from livery.footman import Arg, ask, doc, fail
from livery.forge import ForgeError, PullRequest, Repository
from livery.workshop import forge_kind, record_stack, state_store

#: Conventional branch kinds accepted by ``start``.
BRANCH_KINDS = ("feat", "fix", "chore", "docs", "refactor")
KINDS = BRANCH_KINDS
#: Maximum length of a generated branch or worktree slug.
SLUG_CAP = 40
#: Environment variable overriding where ``fm start`` creates linked worktrees.
WORKTREE_HOME_VARIABLE = "WORKSHOP_WORKTREE_HOME"
_PLAIN_BRANCH_RE = re.compile(rf"^({'|'.join(BRANCH_KINDS)})/([a-z0-9][a-z0-9-]*)$")
_PR_REF_RE = re.compile(r"^(?:pr/|!)([1-9][0-9]*)$")


@dataclass(frozen=True)
class _StartOverrides:
    worktree_name: str = ""
    briefing: str = ""
    started: str = ""
    display_ref: str = ""


_START_OVERRIDES: contextvars.ContextVar[_StartOverrides | None] = (
    contextvars.ContextVar("_livery_workshop_start_overrides", default=None)
)


@contextlib.contextmanager
def start_context(
    *,
    worktree_name: str = "",
    briefing: str = "",
    started: str = "",
    display_ref: str = "",
) -> Generator[None]:
    """Supply worktree, briefing, and display overrides for a delegated ``start``.

    Used by extensions that override ``start`` with ``@task(override=True)``
    before calling through via [livery.footman.inherited][].

    Args:
        worktree_name: Directory name under
            [livery.extensions.workflow.worktree_home][]; defaults to
            ``<kind>-<slug>`` when empty.
        briefing: Initial agent briefing text; defaults to a branch-only prompt
            when empty.
        started: Announcement string printed when the branch is created;
            defaults to the branch name when empty.
        display_ref: Reference spelling used in dirty-tree refusal hints;
            defaults to the branch name when empty.

    Yields:
        Nothing; restores the previous overrides on exit.
    """
    token = _START_OVERRIDES.set(
        _StartOverrides(
            worktree_name=worktree_name,
            briefing=briefing,
            started=started,
            display_ref=display_ref,
        )
    )
    try:
        yield
    finally:
        _START_OVERRIDES.reset(token)


def _workspace() -> Path:
    from livery.workshop import workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    return root


def _repo(root: Path) -> Repository:
    from livery.workshop import this_repository

    return this_repository(root)


def parse_pr_ref(ref: str) -> int | None:
    """Parse an explicit pull-request reference (``pr/<N>`` or ``!<N>``), or None."""
    match = _PR_REF_RE.match(ref.strip())
    return int(match.group(1)) if match is not None else None


def _main_root(root: Path) -> Path:
    """The primary checkout root for *root*, or *root* when not a git checkout."""
    if (root / ".git").exists():
        return git.main_checkout(root)
    return root


def _configured_worktrees_dir(main_root: Path) -> str:
    """Read optional ``[workspace] worktrees-dir`` from *main_root*/workshop.toml."""
    contract = main_root / "workshop.toml"
    if not contract.is_file():
        return ""
    try:
        data = tomllib.loads(contract.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return ""
    workspace = data.get("workspace")
    if not isinstance(workspace, dict):
        return ""
    raw = workspace.get("worktrees-dir")
    return raw.strip() if isinstance(raw, str) else ""


def _resolve_worktree_dir(raw: str, main_root: Path) -> Path:
    """Resolve *raw* worktree root path relative to *main_root* unless absolute."""
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate
    return (main_root / candidate).resolve()


def worktree_home(root: Path) -> Path:
    """Where this repository's linked worktrees live.

    Resolution order:

    1. ``WORKSHOP_WORKTREE_HOME`` environment variable (relative paths resolve
       against the repository's main checkout root).
    2. ``[workspace] worktrees-dir`` in root ``workshop.toml`` (same resolution).
    3. Default ``<footman.data_dir()>/worktrees/<main_checkout_name>``.

    Args:
        root: Path to the workspace checkout or one of its worktrees.

    Returns:
        The directory holding linked worktrees for this repository.
    """
    main_root = _main_root(root)
    env_raw = os.environ.get(WORKTREE_HOME_VARIABLE, "").strip()
    if env_raw:
        return _resolve_worktree_dir(env_raw, main_root)
    configured = _configured_worktrees_dir(main_root)
    if configured:
        return _resolve_worktree_dir(configured, main_root)
    return footman.data_dir() / "worktrees" / main_root.name


def _sweep_before_start(root: Path, home: Path) -> None:
    """Sweep finished worktrees under *home* without touching unrelated directories."""
    from livery.extensions.workflow._sweep import sweep_worktrees, sweep_worktrees_in

    default_home = footman.data_dir() / "worktrees" / _main_root(root).name
    if home == default_home:
        lines = sweep_worktrees(home.parent, dry_run=False)
    else:
        lines = sweep_worktrees_in(home, dry_run=False)
    for line in lines:
        print(f"  {line}")


def _remote_unmerged(repo: Repository, root: Path, branch: str) -> str:
    """Return ``origin/<branch>``'s SHA if it holds unmerged remote work, else ''."""
    remote_sha = git.remote_head(root, branch)
    if not remote_sha:
        return ""
    try:
        if git.is_ancestor(root, remote_sha, "origin/main"):
            return ""
    except git.GitError:
        pass
    try:
        pr = repo.pr.find_by_head(branch, state="all")
    except (ForgeError, OSError):
        pr = None
    if pr is None:
        try:
            pr = repo.pr.find_by_head_sha(remote_sha)
        except (ForgeError, OSError):
            pr = None
    if pr is not None and pr.merged and (not pr.head_sha or pr.head_sha == remote_sha):
        return ""
    return remote_sha


def _pr_refspecs(root: Path, number: int) -> tuple[str, ...]:
    """Candidate remote PR/MR head refs ordered for this workspace's forge."""
    try:
        kind = forge_kind(root)
    except Exception:
        kind = ""
    if kind == "gitlab":
        return (
            f"refs/merge-requests/{number}/head",
            f"refs/pull/{number}/head",
        )
    return (
        f"refs/pull/{number}/head",
        f"refs/merge-requests/{number}/head",
    )


def _fetch_pr_ref(root: Path, pr: PullRequest) -> tuple[str, str, bool]:
    """Resolve *(local_branch, start_ref, track)* for open pull request *pr*.

    Uses ``origin/<head_branch>`` with upstream tracking when *pr* comes
    from the same repository and its branch exists on ``origin``. Falls
    back to fetching ``refs/pull/<N>/head`` or
    ``refs/merge-requests/<N>/head`` for fork PRs or deleted/unlisted
    head refs.
    """
    head_branch = pr.head_branch
    if (
        head_branch
        and head_branch != "main"
        and not pr.is_fork
        and git.remote_head(root, head_branch)
    ):
        return head_branch, f"origin/{head_branch}", True
    for ref in _pr_refspecs(root, pr.number):
        res = git.call(root, "fetch", "origin", f"{ref}:{ref}")
        if res.code == 0:
            local_branch = (
                head_branch
                if head_branch and head_branch != "main" and not pr.is_fork
                else f"pr/{pr.number}"
            )
            return local_branch, ref, False
    if head_branch and head_branch != "main" and git.remote_head(root, head_branch):
        return head_branch, f"origin/{head_branch}", True
    fail(
        f"PR #{pr.number} ({head_branch or 'unknown branch'}) could not be fetched"
        " from origin"
    )


def _pr_worktree_name(branch: str, number: int) -> str:
    """Derive a safe worktree directory name for a checked-out pull request."""
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", branch).strip("-")
    return cleaned or f"pr-{number}"


def start_pr(
    number: int,
    *,
    wip: bool = False,
    worktree: bool = True,
    agent: str = "",
    prompt: str = "",
    open: str = "",
) -> None:
    """Check out an open pull request into a linked worktree (or in place).

    Supports same-repository and fork pull requests across GitHub, Gitea,
    and GitLab. Refuses clearly when PR *number* does not exist, is
    already merged, or is closed unmerged. Re-enters an existing worktree
    holding the PR's branch when one already exists.
    """
    root = _workspace()
    repo = _repo(root)
    pr = repo.pr.get(number)
    if pr is None:
        fail(f"pull request #{number} does not exist in this repository")
    if pr.merged:
        fail(f"PR #{number} is already merged; nothing to continue")
    if pr.state != "open":
        fail(f"PR #{number} is closed unmerged; reopen it before continuing")
    if agent:
        worktree = True
    fetch_base(root)
    local_branch, start_ref, track = _fetch_pr_ref(root, pr)
    home = worktree_home(root)
    path = home / _pr_worktree_name(local_branch, number)
    briefing = f"Continue PR #{number}: {pr.title}"
    if pr.body:
        briefing = f"{briefing}\n\n{pr.body}"

    if worktree:
        _sweep_before_start(root, home)
        held = _started_at(root, local_branch, path)
        if held is not None:
            print(f"  already started: PR #{number} ({local_branch}) at {held}")
            if held == path:
                _provision(path)
            if agent:
                _launch_agent(agent, held, briefing, local_branch, prompt)
                return
            _open_work(held, open)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if git.local_branch_exists(root, local_branch):
            git.run(root, "worktree", "add", str(path), local_branch)
            print(
                f"  worktree {path} on PR #{number} ({local_branch}),"
                " its own commits kept"
            )
        elif track:
            git.run(
                root,
                "worktree",
                "add",
                "--track",
                "-b",
                local_branch,
                str(path),
                start_ref,
            )
            print(f"  worktree {path} on PR #{number} (tracking {start_ref})")
        else:
            git.run(root, "worktree", "add", "-b", local_branch, str(path), start_ref)
            print(f"  worktree {path} on PR #{number} ({start_ref})")
        _provision(path)
        if agent:
            _launch_agent(agent, path, briefing, local_branch, prompt)
            return
        _open_work(path, open)
        return

    if not git.is_clean(root):
        if wip:
            git.commit_all(root, f"chore(wip): parked by start (pr/{number})")
            print("  parked the working tree (squash-only merging evaporates it)")
        else:
            fail(
                "the working tree has uncommitted changes.\n"
                f"  Park them and reuse this checkout:  {footman.prog()} start --wip"
                f" --no-worktree pr/{number}\n"
                "  Or work in a linked worktree:       "
                f"{footman.prog()} start pr/{number}"
            )
    if git.local_branch_exists(root, local_branch):
        git.switch(root, local_branch)
        print(f"  already started: back on PR #{number} ({local_branch})")
        return
    if track:
        git.run(root, "checkout", "--track", "-b", local_branch, start_ref)
        print(f"  on PR #{number} (tracking {start_ref})")
    else:
        git.run(root, "checkout", "-b", local_branch, start_ref)
        print(f"  on PR #{number} ({start_ref})")


def _provision(path: Path) -> None:
    """Sync the worktree at *path*, so its first gate finds what it reads; idempotent.

    A failure is said and not fatal: the worktree exists, and running
    the start again, or a sync in it, repairs it.
    """
    provision = tools.uv.opts(cwd=path, nofail=True, recorded=False)(
        "run", footman.prog(), "sync"
    )
    if provision.code != 0:
        print(f"  Note: `{footman.prog()} sync` in the worktree failed; run it there")


def start_branch(
    ref: str = "",
    from_: str = "",
    wip: bool = False,
    worktree: bool = True,
    agent: str = "",
    prompt: str = "",
    open: str = "",
) -> None:
    """Start a plain ``<kind>/<slug>`` branch from a fetched base.

    The implementation behind the base ``start`` verb, exported so
    overriding extensions can also call through outside a footman task
    context (such as direct Python unit tests).

    Args:
        ref: Branch name of the form ``<kind>/<slug>`` (for example
            ``docs/the-plan``).
        from_: Pushed, unmerged parent branch to base on instead of ``main``.
        wip: Park a dirty checkout as a commit when ``worktree=False``.
        worktree: Open the work in a linked worktree when True.
        agent: Coding agent executable to launch in the worktree.
        prompt: Extra prompt appended to the agent's briefing.
        open: How to open the worktree: ``shell``, ``code``, or ``none``.
    """
    if not ref:
        fail(
            f"name the branch to start: `{footman.prog()} start docs/the-plan`"
            f" (`<kind>/<slug>` with a kind of {', '.join(BRANCH_KINDS)},"
            " or `pr/<N>` / `!<N>` for an open pull request)"
        )
    pr_number = parse_pr_ref(ref)
    if pr_number is not None:
        if from_:
            fail(f"--from cannot be combined with pull request reference {ref!r}")
        start_pr(
            pr_number,
            wip=wip,
            worktree=worktree,
            agent=agent,
            prompt=prompt,
            open=open,
        )
        return
    plain = _PLAIN_BRANCH_RE.match(ref)
    if plain is None:
        fail(
            f"{ref!r} is not a branch this verb starts: spell it"
            f" `<kind>/<slug>` with a kind of {', '.join(BRANCH_KINDS)} and a"
            " lowercase slug (`docs/the-plan`), or `pr/<N>` / `!<N>`"
        )
    root = _workspace()
    repo = _repo(root)
    if agent:
        worktree = True
    kind, slug = plain.group(1), plain.group(2)
    branch = ref
    overrides = _START_OVERRIDES.get() or _StartOverrides()
    home = worktree_home(root)
    path = home / (overrides.worktree_name or f"{kind}-{slug}")
    briefing = overrides.briefing or f"Work on branch {branch}."
    started = overrides.started or branch
    display_ref = overrides.display_ref or ref

    fetch_base(root)
    base = "main"
    if from_:
        if from_ == branch:
            fail(f"--from={from_} names the branch being started")
        if not git.remote_head(root, from_):
            fail(
                f"origin has no branch {from_!r} to start on: push the parent"
                f" first (`{footman.prog()} submit` in its worktree), then"
                " start on it"
            )
        base = from_
    if worktree:
        _sweep_before_start(root, home)
        held = _started_at(root, branch, path)
        if held is not None:
            print(f"  already started: {branch} at {held}")
            if held == path:
                # A start that failed after the worktree existed (a sync
                # that met no network) left it unsynced; running the
                # start again is the recovery, so it syncs again.
                _provision(path)
            if agent:
                _launch_agent(agent, held, briefing, branch, prompt)
                return
            _open_work(held, open)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if _kept(repo, root, branch):
            # The branch outlived its worktree and is not finished work:
            # a worktree on its own tip re-enters it, its commits kept.
            git.run(root, "worktree", "add", str(path), branch)
            print(f"  worktree {path} on {branch}, its own commits kept")
        elif not from_ and _remote_unmerged(repo, root, branch):
            # An unmerged remote branch already exists on origin: track it
            # rather than silently cutting a diverging branch from main.
            git.run(
                root,
                "worktree",
                "add",
                "--track",
                "-b",
                branch,
                str(path),
                f"origin/{branch}",
            )
            print(f"  worktree {path} tracking origin/{branch}")
        else:
            git.run(root, "worktree", "add", str(path), "-b", branch, f"origin/{base}")
            print(f"  worktree {path} on {started}")
            _record_parent(root, branch, from_)
        _provision(path)
        if agent:
            _launch_agent(agent, path, briefing, branch, prompt)
            return
        _open_work(path, open)
        return
    if not git.is_clean(root):
        if wip:
            git.commit_all(root, f"chore(wip): parked by start ({branch})")
            print("  parked the working tree (squash-only merging evaporates it)")
        else:
            fail(
                "the working tree has uncommitted changes.\n"
                f"  Park them and reuse this checkout:  {footman.prog()} start --wip"
                f" --no-worktree {display_ref}\n"
                "  Or work in a linked worktree:       "
                f"{footman.prog()} start {display_ref}"
            )
    start_here(root, repo, branch, base=base, parent=from_, started=started)


@footman.task(interactive=True, serial=True)
def start(
    ref: Annotated[Arg[str], ask()] = "",
    from_: Annotated[
        str,
        doc("start on this pushed, unmerged branch instead of main; submit targets it"),
    ] = "",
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
    """Start work on a branch ``<kind>/<slug>`` from a fetched base.

    REF is ``<kind>/<slug>`` (``docs/the-plan``, ``feat/my-thing``) with
    a conventional kind and lowercase slug. Every branch starts from a
    fetched ``origin/main``, so a stale base is impossible;
    ``--from=<branch>`` starts on a pushed, unmerged parent instead and
    records the parent with the commit the branch starts from.
    ``fm submit`` targets the parent until it has merged, and
    ``fm sync`` and ``fm submit`` move the branch's own commits when the
    parent moves or merges. A worktree under the runner's home is the
    default, entered in a shell when a person is at the terminal
    (``--open=code`` opens the editor instead, ``--open=none`` prints
    the path); ``--no-worktree`` reuses this checkout, where a dirty
    tree refuses naming ``--wip`` (park the tree as a commit;
    squash-only merging evaporates it) as the escape. ``--agent``
    launches the named agent in the worktree with a minimal briefing;
    the worktree's own instructions are the real ones. Re-running on
    started work re-enters it, in whichever tree holds the branch. A
    local branch no tree holds is re-entered on its own tip, unless its
    pull request merged and took that tip: the branch is finished work,
    so it goes and the start begins fresh.
    """
    start_branch(
        ref=ref,
        from_=from_,
        wip=wip,
        worktree=worktree,
        agent=agent,
        prompt=prompt,
        open=open,
    )


@footman.task(serial=True)
def finish(
    ref: Annotated[
        Arg[str], doc("worktree name, branch name, or issue number to clean up")
    ] = "",
    all: Annotated[
        bool, doc("clean up every merged worktree and branch in this repository")
    ] = False,
    dry_run: Annotated[
        bool, doc("say what would be cleaned up, touch nothing")
    ] = False,
) -> None:
    """Clean up finished work: remove a landed worktree or step off a merged branch.

    The inverse of ``start`` for work whose pull request has already
    merged. Without *REF* or ``--all``: inside a linked worktree,
    removes it and its local branch; in the main checkout on a merged
    branch, switches onto an up-to-date ``main`` and removes the
    branch. With *REF* (a worktree name, local branch name, or number),
    cleans up that one target. With ``--all``, cleans up every merged
    worktree and local branch in this repository without touching caches
    or the state store.

    Work that is unmerged, dirty, or holds commits ahead of its merged
    pull request is always kept and named.
    """
    from livery.extensions.workflow._sweep import finish_flow

    finish_flow(_workspace(), ref, all_=all, dry_run=dry_run)


def fetch_base(root: Path) -> None:
    """Fetch origin's heads and the state store in one round trip; print its lines.

    What a start does before it cuts a branch: the base is origin's
    and the store's row series are what the branch's first gate reads,
    the shape a sync's own fetch has.

    Raises:
        Failed: when origin could not be fetched, in git's words.
    """
    from livery.git import fetch_store
    from livery.workshop import mirrored_prefixes, mirrored_series, store_lines

    fetched = fetch_store(
        state_store(root),
        series=mirrored_series(root),
        prefixes=mirrored_prefixes(root),
        branches=True,
    )
    if fetched.why:
        fail(f"origin could not be fetched: {fetched.why}")
    for line in store_lines(fetched):
        print(line)


def start_here(
    root: Path,
    repo: Repository,
    branch: str,
    *,
    base: str = "main",
    parent: str = "",
    started: str = "",
) -> None:
    """Start *branch* in this checkout from ``origin/<base>``, or re-enter it.

    The in-place half of ``start``, which the balancer's submit calls
    too ([livery.workshop._balance.submit][]). A local *branch* that is
    not finished work is switched to as it stands; one whose pull
    request merged goes, and the start begins fresh. ``origin/<base>``
    is read as the last fetch left it, so `fetch_base` comes first.
    The working tree is the caller's to check: a dirty one carries
    its changes onto the branch. *parent* records the branch ``fm
    submit`` targets until it merges; *started* is how the branch is
    announced, its name when empty.
    """
    if _kept(repo, root, branch):
        git.switch(root, branch)
        print(f"  already started: back on {branch}")
        return
    if not parent and _remote_unmerged(repo, root, branch):
        git.run(root, "checkout", "--track", "-b", branch, f"origin/{branch}")
        print(f"  tracking origin/{branch}")
        return
    git.run(root, "checkout", "-b", branch, f"origin/{base}")
    print(f"  on {started or branch}")
    _record_parent(root, branch, parent)


def _started_at(root: Path, branch: str, path: Path) -> Path | None:
    """Where *branch*'s started work is: its worktree, another tree, or this checkout.

    None when no tree holds the branch. The branch alone is not started
    work: a merged one outlives the worktree its merge removed.
    """
    if path.is_dir():
        return path
    if tree := worktree_for(root, branch):
        return Path(tree)
    if git.current_branch(root) == branch:
        return root
    return None


def _kept(repo: Repository, root: Path, branch: str) -> bool:
    """Whether *branch* exists and stays to be re-entered; the line says why.

    A branch whose pull request merged and took its tip is finished
    work: the janitor's rule ([livery.workshop._sweep.sweep_branch][])
    drops it here, and the start begins fresh from the base. Any other
    branch keeps its commits.
    """
    if not git.local_branch_exists(root, branch):
        return False
    from livery.extensions.workflow._sweep import sweep_branch

    went, line = sweep_branch(
        root,
        branch,
        current=git.current_branch(root),
        dry_run=False,
        repo=repo,
    )
    print(f"  {line}")
    return not went


def _record_parent(root: Path, branch: str, parent: str) -> None:
    """Record *parent* as the base ``fm submit`` targets for *branch*; none, nothing.

    The parent's pushed tip is recorded beside it: *branch* starts
    there, so the commits after it are the branch's own, which is what
    ``fm sync`` moves when the parent moves or merges.
    """
    if not parent:
        return
    record_stack(root, branch, parent, git.sha_of(root, f"origin/{parent}"))
    print(f"  parent: {parent} (`{footman.prog()} submit` targets it until it merges)")


def _launch_agent(
    name: str, path: Path, briefing: str, branch: str, prompt: str
) -> None:
    """Hand the work to the agent in its worktree; a terminal handoff.

    The briefing is minimal on purpose: the worktree carries the
    project's own instructions, and repeating them here would drift.
    Nothing after the exec runs.
    """
    briefing = f"{briefing}\n\nYou are on branch {branch}."
    if prompt:
        briefing += f"\n\n{prompt}"
    executable = "claude" if name in ("", "claude") else name
    os.chdir(path)
    try:
        os.execvp(executable, [executable, briefing])
    except OSError:
        fail(f"agent '{executable}' is not installed on this machine")


def _open_work(path: Path, how: str) -> None:
    from livery.workshop import START_PATH_VARIABLE

    target = os.environ.get(START_PATH_VARIABLE, "")
    if target and not how:
        # The shell function around `start` names a file: the caller's
        # own shell enters the worktree, so no child shell is opened.
        Path(target).write_text(str(path), "utf-8")
        print(f"  the worktree is at {path}; this shell enters it")
        return
    mode = how or ("shell" if footman.attended() else "none")
    if mode == "code":
        try:
            tools.code.opts(nofail=True, recorded=False)(str(path))
        except (OSError, tools.ToolError):
            # Opening an editor is a convenience, never the work: a
            # machine without `code` gets the path instead.
            print(f"  `code` is not on PATH; the worktree is at {path}")
    elif mode == "shell":
        from livery.workshop import launch_shell

        os.chdir(path)
        launch_shell("", root=path)
    elif mode == "none":
        print(f"  the worktree is at {path}")
    else:
        fail(f"unknown open mode {how!r}: shell, code, or none")
