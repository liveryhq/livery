"""Branch start and cleanup verbs: ``start`` and ``finish``.

``start`` opens a feature branch ``<kind>/<slug>`` from a fetched
``origin/main`` (or a pushed, unmerged parent with ``--from``), in a
linked worktree under the runner's data directory by default.
``finish`` is its inverse for work whose pull request has already
merged.

Extensions such as ``issues`` override ``start`` via
``@task(override=True)`` and call through to this task using
[livery.footman.inherited][] inside a [livery.workshop.start_context][]
to customize the worktree name, agent briefing, and display strings.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import livery.footman as footman
import livery.toolroom.tools as tools
from livery import git
from livery.footman import Arg, ask, doc, fail
from livery.forge import Repository
from livery.workshop import _stack
from livery.workshop._ci_context import state_store
from livery.workshop._submit import worktree_for

#: Conventional branch kinds accepted by ``start``.
BRANCH_KINDS = ("feat", "fix", "chore", "docs", "refactor")
KINDS = BRANCH_KINDS
#: Maximum length of a generated branch or worktree slug.
SLUG_CAP = 40
_PLAIN_BRANCH_RE = re.compile(rf"^({'|'.join(BRANCH_KINDS)})/([a-z0-9][a-z0-9-]*)$")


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
        worktree_name: Directory name under [livery.workshop.worktree_home][];
            defaults to ``<kind>-<slug>`` when empty.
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
    from livery.workshop._extensions import workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    return root


def _repo(root: Path) -> Repository:
    from livery.workshop._forge_lane import this_repository

    return this_repository(root)


def worktree_home(root: Path) -> Path:
    """Where this repository's worktrees live under the runner's home.

    The folder is named after the repository's main checkout, which git
    reports from any of its worktrees, so work started inside a
    worktree lands beside the rest. A directory that is no checkout is
    named by itself.

    Args:
        root: Path to the workspace checkout or one of its worktrees.

    Returns:
        The directory holding linked worktrees for this repository.
    """
    name = root.name
    if (root / ".git").exists():
        name = git.main_checkout(root).name
    return footman.data_dir() / "worktrees" / name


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
            f" (`<kind>/<slug>` with a kind of {', '.join(BRANCH_KINDS)})"
        )
    plain = _PLAIN_BRANCH_RE.match(ref)
    if plain is None:
        fail(
            f"{ref!r} is not a branch this verb starts: spell it"
            f" `<kind>/<slug>` with a kind of {', '.join(BRANCH_KINDS)} and a"
            " lowercase slug (`docs/the-plan`)"
        )
    root = _workspace()
    repo = _repo(root)
    if agent:
        worktree = True
    kind, slug = plain.group(1), plain.group(2)
    branch = ref
    overrides = _START_OVERRIDES.get() or _StartOverrides()
    path = worktree_home(root) / (overrides.worktree_name or f"{kind}-{slug}")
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
        from livery.workshop._sweep import sweep_worktrees

        for line in sweep_worktrees(worktree_home(root).parent, dry_run=False):
            print(f"  {line}")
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


@footman.task(interactive=True)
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
    from livery.workshop._sweep import finish_flow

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
    from livery.workshop._series import mirrored_prefixes, mirrored_series
    from livery.workshop._sync import store_lines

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
    from livery.workshop._sweep import sweep_branch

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
    _stack.record_stack(root, branch, parent, git.sha_of(root, f"origin/{parent}"))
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
    from livery.workshop._env_tasks import START_PATH_VARIABLE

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
        from livery.workshop._shell import launch_shell

        os.chdir(path)
        launch_shell("")
    elif mode == "none":
        print(f"  the worktree is at {path}")
    else:
        fail(f"unknown open mode {how!r}: shell, code, or none")
