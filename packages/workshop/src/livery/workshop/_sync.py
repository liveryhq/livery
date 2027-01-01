"""``fm sync``: deliver every mounted extension's content to the repository.

Walked in composition order, the base first, and the instance always
wins last: the files each extension ships under ``content/``, composed
by the fragment engine, where an extension takes another's file only
by declaring it, and the files each extension's code writes from its
``[fragments]`` renders ([livery.workshop._shipped_files][]). A file
that belongs to this checkout alone goes through the materialiser: a
link where it can, a copy where not, and an edited copy kept and named.

Idempotent: a second run changes nothing and says nothing.
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NamedTuple

import livery.footman as footman
from livery import git
from livery.footman import Failed, Forward, doc, fail, step, task
from livery.workshop import _stack
from livery.workshop._ci_context import state_store

if TYPE_CHECKING:
    from collections.abc import Generator

    from livery.git import Fetched
    from livery.workshop._queries import WorkspaceLock

from livery.workshop._extensions import (
    workspace_root,
)


def sync_workspace(root: Path, *, local_only: bool = False) -> list[str]:
    """Deliver every extension's content into *root*; the summary lines.

    The engine behind ``fm sync``, separated so tests drive it against
    temporary trees. *local_only* writes no file a commit holds: the
    local outputs alone.
    """
    from livery.workshop._shipped_files import deliver

    return deliver(root, local_only=local_only)


def _foreign_authors(root: Path, since: str) -> set[str]:
    """Author emails of the commits after *since* a rebase would rewrite; never mine."""
    me = git.author_email(root)
    authors = git.run(root, "log", "--format=%ae", f"{since}..HEAD").strip()
    return {email for email in authors.splitlines() if email and email != me}


def _rebase_args(onto: str, upstream: str) -> tuple[str, ...]:
    """The rebase's arguments: onto *onto*, the commits after *upstream* when given."""
    return ("--onto", onto, upstream) if upstream else (onto,)


def resolve_receipts(root: Path) -> bool:
    """Resolve a stopped merge or rebase whose every conflict is a render receipt.

    Returns whether it did. Each conflicted receipt file is merged key
    by key ([livery.workshop._fragment_engine.merge_receipts][]), with
    the files beside it as the conflict left them, and staged. A
    conflict in any other file leaves everything as it is, for the
    caller's own path.
    """
    from pathlib import PurePosixPath

    from livery.workshop._fragment_engine import (
        RENDERED_MANIFEST,
        merge_receipt_books,
        receipts_book_from,
        write_receipts,
    )

    unmerged = git.unmerged_paths(root)
    if not unmerged or any(
        PurePosixPath(path).name != RENDERED_MANIFEST for path in unmerged
    ):
        return False
    for path, stages in git.staged_texts(root, unmerged).items():
        directory = (root / path).parent
        merged = merge_receipt_books(
            *(receipts_book_from(text or "") for text in stages),
            beside=directory,
        )
        write_receipts(directory, merged)
        print(f"  {path}: the two sides' receipts merged, file by file")
    git.add(root, *unmerged)
    return True


def _try_rebase(root: Path, onto: str, upstream: str = "") -> tuple[str, str]:
    """Attempt a rebase onto *onto*; how it ended and, when it failed, git's words.

    The outcome is ``clean``, ``conflict`` or ``failed``.

    With *upstream*, only the commits after it move. A stop whose
    conflicts are all render receipts resolves them and goes on
    ([livery.workshop._sync.resolve_receipts][]). Any other stop is
    aborted, so the branch is exactly as it was: the caller decides
    whether a person resolves it. It stopped on a conflict when paths
    are left unmerged. Anything else that stops it, a commit the signer
    refused or a hook, is ``failed`` with git's own words: each needs
    another next act, and only git's words say which.
    """
    try:
        git.run(root, "rebase", *_rebase_args(onto, upstream))
        return "clean", ""
    except git.GitError as error:
        stopped = error
    while resolve_receipts(root):
        try:
            # Continuing an automated receipt merge must never open a
            # person's editor or fail under an ambient GIT_EDITOR=false.
            git.run(
                root,
                "rebase",
                "--continue",
                env={**os.environ, "GIT_EDITOR": "true"},
            )
        except git.GitError as error:
            stopped = error
            continue
        return "clean", ""
    unmerged = git.unmerged_paths(root)
    git.run(root, "rebase", "--abort")
    return ("conflict", "") if unmerged else ("failed", str(stopped))


def _rebase_step(
    root: Path, onto: str, *, interactive: bool, upstream: str = ""
) -> bool:
    """One rebase of the current branch onto *onto*; whether it landed.

    With *upstream*, only the commits after it move: a stacked branch's
    own. Foreign-authored commits gate the rebase: rewriting them
    orphans every other copy of the branch, so the shared-branch case
    goes through ``fm rebase --merge`` (a merge) unless a person says
    otherwise. A conflicted rebase is never entered silently: an
    interactive run may choose to resolve it now, everything else
    parks with the teaching. A rebase stopped by anything other than a
    conflict leaves the branch as it was and prints git's words.
    """
    import livery.footman as footman

    branch = git.current_branch(root)
    foreign = _foreign_authors(root, upstream or onto)
    if foreign:
        listed = ", ".join(sorted(foreign))
        if not (
            interactive
            and footman.confirm(
                f"rebasing {branch} onto {onto} rewrites commits by"
                f" {listed}; their copies would be orphaned. Rebase anyway?"
            )
        ):
            print(
                f"  left {branch} behind {onto}: it carries commits by"
                f" {listed}, and rewriting them orphans every other copy."
                " Bring the base in by merge instead:"
                f" `{footman.prog()} rebase --merge`."
            )
            return False
    outcome, said = _try_rebase(root, onto, upstream)
    if outcome == "clean":
        print(f"  rebased {branch} onto {onto}")
        return True
    if outcome == "failed":
        print(
            f"  left {branch} behind {onto}: the rebase stopped, and not on a"
            " conflict. git said:"
        )
        for line in said.splitlines():
            print(f"    {line}")
        print(f"  Fix what git names, then run `{footman.prog()} sync` again.")
        return False
    if interactive and footman.confirm(
        f"rebasing {branch} onto {onto} hits conflicts. Start the rebase"
        " and resolve them now?"
    ):
        import contextlib

        with contextlib.suppress(git.GitError):
            git.run(root, "rebase", *_rebase_args(onto, upstream))
        raise SystemExit(
            "  the rebase is started and waiting on you: resolve the"
            f" conflicts, `git rebase --continue`, then run `{footman.prog()} sync`"
            " again."
        )
    print(
        f"  left {branch} behind {onto}: the rebase has conflicts. Run"
        f" `{footman.prog()} sync` interactively to resolve them, or bring the base in"
        f" by merge with `{footman.prog()} rebase --merge`."
    )
    return False


def restack(
    root: Path,
    branch: str,
    *,
    interactive: bool,
    stack: tuple[str, str] | None = None,
) -> bool | None:
    """Move a stacked branch's own commits onto its parent, or onto main once it merged.

    A branch ``fm start --from`` began carries its parent's commits
    under its own. The ones after the recorded start commit are the
    branch's own whatever the parent became since, so they move alone:
    onto the parent's new tip when the parent moved, onto
    ``origin/main`` once the parent merged and origin deleted it. A
    parent squashed from several commits then moves nothing it
    carried, where a plain rebase replays those commits against their
    squash and conflicts. A branch started before the start commit was
    recorded, or moved by hand off it since, falls back on git's own
    matching, which drops a parent that landed as one commit. A branch
    whose parent is still open and unchanged is left where it is: main
    reaches it through the parent.

    Returns whether the branch moved; None when it was left behind; a
    branch that is not stacked returns False. *stack* is the branch's
    stack when the caller read it already; read here otherwise.
    """
    parent, tip = stack if stack is not None else _stack.stack(root, branch)
    if not parent:
        return False
    if tip and not git.is_ancestor(root, tip, "HEAD"):
        tip = ""  # moved by hand since: its history no longer holds the start
    merged = parent not in git.remote_branches(root, parent)
    onto = "origin/main" if merged else f"origin/{parent}"
    if not merged:
        target = git.sha_of(root, onto)
        if tip == target or (not tip and git.is_ancestor(root, target, "HEAD")):
            if not tip:
                _stack.record_stack(root, branch, parent, target)
            return False
    if not _rebase_step(root, onto, interactive=interactive, upstream=tip):
        return None
    if merged:
        _stack.forget_stack(root, branch)
        print(f"  {parent} has merged: {branch} stands on main now")
    else:
        _stack.record_stack(root, branch, parent, git.sha_of(root, onto))
    return True


def _run_sync_branch_hooks(root: Path, branch: str) -> bool:
    """Ask listed extensions' ``sync.branch`` hooks to handle *branch*."""
    if not (root / "workshop.toml").is_file():
        return False
    from livery.workshop._queries import SYNC_BRANCH_HOOK, answer

    return any(hook(root, branch) for hook in answer(root, SYNC_BRANCH_HOOK))


def continue_on_moved_code(
    root: Path, before: str, after: str, *, verb: str = "sync"
) -> bool:
    """Hand the command to a fresh process when the checkout moved under it.

    The modules this process imported are the checkout's old code;
    what follows a move reads the new source, and a mixed process
    fails on the first changed signature. The handoff re-runs the
    same command through uv on the code now on disk; *verb* names it
    in the line. Returns False when nothing moved; when the re-run
    cannot start it is named and the command continues on the loaded
    code, which returns True.
    """
    if after == before:
        return False
    from livery.workshop import _reconcile

    print(
        f"  the checkout moved from {before[:12]} to {after[:12]}; the {verb}"
        " continues on that code"
    )
    _reconcile._reexec(root, _reconcile.MOVED)  # pyright: ignore[reportPrivateUsage]
    return True


def resync_after_move(
    root: Path, before: str, after: str, *, verb: str = "workflow"
) -> bool:
    """Sync and re-exec when *after* differs from *before* and the env is stale.

    Args:
        root: Workspace root directory.
        before: Commit SHA before base integration.
        after: Commit SHA after base integration.
        verb: Human-readable command name printed in the handoff message.

    Returns:
        ``True`` when the checkout moved, the environment was stale, and the
        handoff ran; ``False`` otherwise.
    """
    if after == before or not (root / "workshop.toml").is_file():
        return False
    from livery.workshop import _reconcile

    if not _reconcile.is_cli_process() or not _reconcile.current(root):
        return False
    sync_and_compare(root, frozen=True)
    return continue_on_moved_code(root, before, after, verb=verb)


def continue_on_moved_extensions(root: Path, moved: tuple[str, ...]) -> None:
    """Hand the sync to a fresh process when its install moved a mounted extension.

    *moved* names the base and the extensions whose distribution the
    sync's ``uv sync`` moved or removed; when it names none, nothing
    happens. This process found each extension's directory as it
    mounted it, and reads its declaration, its shipped files and its
    code from there; it reads the base's own files, its contract, its
    starter files and its fragments, from the directory it imported the base
    from.
    An install that replaces an index's wheel with an editable member
    at another path removes that directory, and the member's path joins
    ``sys.path`` only when a process starts; an install from another
    editable tree leaves the old one on disk, no longer installed. The
    fresh process re-runs the command and mounts what the environment
    installs now; an extension the install removed is then one the
    mount finds missing, and the fresh process installs it or refuses,
    naming it. This process does not read a moved extension again,
    because it imported that extension's modules from the old place
    already.

    Raises:
        Failed: when the fresh process cannot start, or the command
            already re-ran once for a moved extension. Nothing was
            delivered after the install then.
    """
    if not moved:
        return
    from livery.workshop import _reconcile

    names = ", ".join(moved)
    print(
        f"  the install moved or removed {names}; the sync continues in a fresh"
        " process, which mounts what is installed now"
    )
    _reconcile._reexec(root, _reconcile.RELOCATED)  # pyright: ignore[reportPrivateUsage]
    fail(
        f"the install moved or removed {names}, and this process cannot mount"
        f" what is installed now: run `{footman.prog()} sync` again. Nothing was"
        " delivered after the install"
    )


def require_mounted(
    root: Path, flags: tuple[str, ...] = (), *, install: bool = True
) -> None:
    """Refuse to render or lock while an extension of the installed set is unmounted.

    The extensions mount when the command starts. One the installed set
    holds and no installed distribution declared then (a commit the sync
    moved onto lists it, or a person just listed it, in the root's list
    or a package's) registered nothing, and a render or a lock without
    it would remove its files and its tools as withdrawn. When the
    environment holds it now, or holds it once ``uv sync`` ran with
    *flags*, the sync hands itself to a fresh process, which mounts it.

    A newly listed extension is in no lock yet, so that ``uv sync``
    cannot install it. With *install*, it is installed the way the
    workspace resolves it: the project file alone is written again,
    and its dev group names the extension's distribution, then ``uv
    sync`` locks and installs through the file's ``[tool.uv.sources]``
    and indexes. An extension the workspace sources from a path or
    from git installs from there. That write reads the contracts
    without judging their keys: a key of an extension no installed
    distribution declares yet, such as the root's ``[python]`` table
    before python is installed, has no declaration to be judged by
    until the install. The fresh process then judges every contract
    over the installed declarations and renders every file with the
    extension mounted.

    One no distribution declares even then refuses, naming it and the
    list that brings it, and so does a handoff that cannot start. Each
    refusal, and an install that fails, first puts back the project
    file, its receipt and ``uv.lock`` as they were before the install,
    so nothing is rendered or locked.

    Raises:
        Failed: when a listed extension cannot be mounted in this process,
            or the install fails.
    """
    from livery.workshop import _reconcile
    from livery.workshop._extensions import (
        declared_in_venv,
        declared_now,
        stale_declarations,
        unmounted,
        where_listed,
    )
    from livery.workshop._uv import run_uv

    def _declared_for(names: tuple[str, ...]) -> tuple[str, ...]:
        found = set(declared_now(names))
        if (
            len(found) < len(names)
            and Path(sys.prefix).resolve() != (root / ".venv").resolve()
        ):
            found.update(declared_in_venv(root, names))
        return tuple(name for name in names if name in found)

    missing = unmounted(root)
    if not missing:
        return
    installed = _declared_for(missing)
    # An environment from before the checkout's declares an extension
    # by an entry point whose package ships no declaration file: its
    # metadata is what `uv sync` brings current. When a local extension
    # member was renamed or removed, that first `uv sync` fails against
    # the stale pyproject.toml; with *install*, fall through to
    # `_install_listed`, which rewrites the project file first.
    sync_failed = False
    if installed != missing or stale_declarations(root):
        try:
            run_uv("sync", *flags, root=root)
        except Failed:
            if not install:
                raise
            sync_failed = True
        else:
            installed = _declared_for(missing)
    absent = [name for name in missing if name not in installed]
    held: dict[str, bytes | None] = {}
    if (absent or sync_failed) and install:
        held = _install_listed(root, flags)
        installed = _declared_for(missing)
        absent = [name for name in missing if name not in installed]
    if absent:
        _put_back(root, held)
        why = (
            "and installing it found no distribution declaring it"
            if install
            else f"and a sync with {' '.join(flags)} installs nothing outside the lock"
        )
        where = where_listed(root)
        named = ", ".join(
            f"{name} ({where[name]})" if name in where else name for name in absent
        )
        fail(
            f"no installed distribution declares {named}, {why}: install the"
            " distribution that ships each, or remove the entry. Nothing was"
            " rendered or locked"
        )
    print(
        f"  extensions installed by this sync: {', '.join(installed)}; the sync"
        " continues with them mounted"
    )
    _reconcile._reexec(root, _reconcile.INSTALLED)  # pyright: ignore[reportPrivateUsage]
    _put_back(root, held)
    fail(
        f"{', '.join(installed)} installed, and this process cannot mount"
        f" them: run `{footman.prog()} sync` again. Nothing was rendered or locked"
    )


def _install_listed(root: Path, flags: tuple[str, ...]) -> dict[str, bytes | None]:
    """Install the missing listed extensions the way the workspace resolves them.

    Writes the project file alone, whose dev group names each listed
    extension's distribution, then runs ``uv sync`` with *flags*, which
    locks first. Besides the environment, the install writes three
    files: the project file, its receipt and ``uv.lock``. An install
    that fails puts them back before the failure goes on.

    Returns:
        What each of the three files held before, None for one that was
        not there, for a refusal that puts them back.
    """
    from livery.workshop._contract import unjudged
    from livery.workshop._fragment_engine import RENDERED_MANIFEST
    from livery.workshop._shipped_files import PROJECT_FILE, deliver_project_file
    from livery.workshop._uv import run_uv

    held = {
        name: (root / name).read_bytes() if (root / name).is_file() else None
        for name in (PROJECT_FILE, RENDERED_MANIFEST, "uv.lock")
    }
    try:
        with unjudged():
            for line in deliver_project_file(root):
                print(line)
        run_uv("sync", *flags, root=root)
    except BaseException:
        _put_back(root, held)
        raise
    return held


def _put_back(root: Path, held: dict[str, bytes | None]) -> None:
    """Write back each file of *held* that moved, or remove one that was not there."""
    moved: list[str] = []
    for name, body in held.items():
        path = root / name
        now = path.read_bytes() if path.is_file() else None
        if now == body:
            continue
        moved.append(name)
        if body is None:
            path.unlink()
        else:
            path.write_bytes(body)
    if moved:
        print(f"  put back as they were before the install: {', '.join(moved)}")


def bring_current(root: Path, *, interactive: bool, fetched: bool = False) -> None:
    """Bring the current checkout up to date; the one-stop's first act.

    ``main`` only ever fast-forwards. A reserved ``workflow/`` branch
    belongs to the engine until its pull request merges, after which
    the checkout steps off it; a detached HEAD names no branch, a
    clone with no ``origin`` has nothing to follow, and a dirty tree
    is never moved: each skips with its note. A feature
    branch fast-forwards onto its moved remote, rebases onto it when
    diverged, then rebases onto the base; a stacked branch follows its
    parent instead ([livery.workshop._sync.restack][]). A rebase of a
    pushed branch finishes the job with the leased force-push, because
    rebased-locally with a stale remote is the worst state. *fetched*
    says origin's heads are not to be fetched here: the one fetch that
    also mirrors the state store brought them already, or the sync is
    offline and the remote-tracking refs the last fetch left stand.
    """
    _ = root
    branch = git.current_branch(root)
    if not branch:
        print("  detached HEAD: nothing to bring current")
        return
    if not git.has_remote(root, "origin"):
        print("  no origin remote: nothing to bring current")
        return
    if not fetched:
        git.fetch(root)
    if branch == "main":
        ahead = git.run(root, "rev-list", "--count", "origin/main..main").strip()
        if ahead != "0":
            print(
                "  main has local commits origin does not: never rebased,"
                " never merged here. Move them to a branch."
            )
            return
        behind = git.run(root, "rev-list", "--count", "main..origin/main").strip()
        if behind == "0":
            return
        try:
            git.run(root, "merge", "--ff-only", "origin/main")
        except Exception as error:
            # The two states need different acts, so the refusal is
            # named with git's own reason, never read as "local
            # commits" (usually it is uncommitted changes in the way).
            print(f"  main is {behind} behind and the fast-forward was refused:")
            print(f"  {error}")
        return
    if _run_sync_branch_hooks(root, branch):
        return
    if not git.is_clean(root):
        print("  uncommitted changes: the branch stays where it is")
        return
    rebased = False
    remote_exists = branch in git.remote_branches(root, "")
    behind_base = git.run(root, "rev-list", "--count", f"{branch}..origin/main").strip()
    if remote_exists:
        ahead_remote = git.run(
            root, "rev-list", "--count", f"origin/{branch}..{branch}"
        ).strip()
        behind_remote = git.run(
            root, "rev-list", "--count", f"{branch}..origin/{branch}"
        ).strip()
        if behind_remote != "0":
            if ahead_remote == "0":
                git.run(root, "merge", "--ff-only", f"origin/{branch}")
                print(f"  fast-forwarded {branch} to origin/{branch}")
            elif not _rebase_step(root, f"origin/{branch}", interactive=interactive):
                return
            else:
                rebased = True
            behind_base = git.run(
                root, "rev-list", "--count", f"{branch}..origin/main"
            ).strip()
    stack = _stack.stack(root, branch)
    parent, _tip = stack
    if parent:
        moved = restack(root, branch, interactive=interactive, stack=stack)
        if moved is None:
            return
        if moved:
            rebased = True
        elif behind_base != "0":
            print(
                f"  {branch} is stacked on {parent}: main reaches it when"
                f" {parent} merges"
            )
    elif behind_base != "0":
        if not _rebase_step(root, "origin/main", interactive=interactive):
            return
        rebased = True
    if rebased and remote_exists:
        # The same commits, rewritten: the lease guards anything a
        # colleague pushed since the fetch above.
        git.push_force(root, branch)
        print(f"  origin/{branch} follows (leased force-push)")


def _uv_flags(
    *,
    frozen: bool = False,
    locked: bool = False,
    offline: bool = False,
    upgrade: bool = False,
) -> tuple[str, ...]:
    """The uv flags for the options this verb was given, in uv's spelling."""
    flags: list[str] = []
    if frozen:
        flags.append("--frozen")
    if locked:
        flags.append("--locked")
    if offline:
        flags.append("--offline")
    if upgrade:
        flags.append("--upgrade")
    return tuple(flags)


@task
def lock(
    upgrade: Forward[bool] = False,
    upgrade_tool: Annotated[
        list[str] | None, doc("move just these tools to their newest")
    ] = None,
    check: Forward[bool] = False,
) -> None:
    """Write both locks: `toolroom.lock` for the tools, `uv.lock` for the venv.

    The pair to `sync`, in uv's shape: this decides what a checkout
    installs and nothing on the machine changes, and `sync` installs
    what these say. An entry that still satisfies its declarations
    stands, so a newer release moves nothing until an upgrade asks.

    ``--upgrade`` moves every entry of both locks to its newest eligible
    version, and ``--check`` reports whether both locks are current and
    writes nothing, exiting non-zero when either would move. Both mean
    the same thing to each half, so both reach both.

    A name does not. ``--upgrade-tool`` names tools and reaches the
    tools alone, because a tool is not a package in ``uv.lock``: for one
    package there, ``uv lock --upgrade-package`` is the verb.
    """
    from livery.workshop._queries import WORKSPACE_LOCKS, answer
    from livery.workshop._tool_tasks import tools_lock
    from livery.workshop._uv import run_uv

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if git.is_sparse_checkout(root):
        fail(
            "sparse cone active: cannot lock a partial workspace;"
            f" run `{footman.prog()} sparse.reset` first"
        )
    extra_allow: tuple[str, ...] = ()
    if upgrade and not check:
        from livery.workshop._dependencies import probe_upgrade_exclude_newer_args

        extra_allow = probe_upgrade_exclude_newer_args(root)
    run_uv(
        "lock",
        *_uv_flags(upgrade=upgrade),
        *extra_allow,
        *(("--check",) if check else ()),
        root=root,
    )
    from livery.workshop._shipped_files import PROJECT_FILE

    if upgrade and not check and extra_allow and (root / PROJECT_FILE).is_file():
        from livery.workshop._templates import apply_project

        pyproject = root / PROJECT_FILE
        before = pyproject.read_bytes()
        apply_project(root)
        if pyproject.read_bytes() != before:
            run_uv("lock", root=root)
    tools_lock(upgrade_tool=upgrade_tool)
    if (root / "workshop.toml").is_file():
        ext_locks: tuple[WorkspaceLock, ...] = answer(root, WORKSPACE_LOCKS)
        for handler in ext_locks:
            handler.write(root, upgrade=upgrade, check=check)


@task(interactive=True)
def sync(
    frozen: Forward[bool] = False,
    locked: Forward[bool] = False,
    offline: Forward[bool] = False,
    before_venv: Annotated[
        bool,
        doc("run only [phases.sync.*] steps declared with before-venv = true"),
    ] = False,
    tools: Annotated[
        str,
        doc("comma-separated toolroom tool names to sync (all when empty)"),
    ] = "",
) -> bool:
    """Bring the checkout current, materialise content, match the lock.

    The one-stop: fast-forward or rebase the current branch (asking
    before anything conflicted or shared; a branch started on another
    with ``fm start --from`` follows its parent; a directory with no git
    history, no repository or no commit, has nothing to follow), remove
    what a removed package left under ``packages/``, fetch origin's
    state store into the checkout's mirror for the gate to read, then
    every extension's fragments, skills, and hooks, then the two locks.
    Both halves match their lock the way uv does: `toolroom.sync` for the
    tools, ``uv sync`` for the environment, each writing its lock when
    there is none or the declarations have moved past it. Last, the
    composed and generated files are written again, since both read the
    locks. Idempotent: re-running it is the recovery procedure.

    The three options are uv's and reach both halves: ``--frozen``
    installs each lock as it is and resolves nothing, ``--locked``
    refuses when a lock is not current, and ``--offline`` uses what the
    machine already holds. As uv's two leave its lock unchanged, ours
    change nothing a commit holds: the branch is not moved and no
    tracked file is written, while the checkout's own untracked files
    are. They differ as uv's do, in whether the locks are judged:
    ``--locked`` refuses a stale one, so CI's setup runs it and a job
    holds what a person's checkout holds; ``--frozen`` takes them as
    they are, which is how the per-command hook brings a checkout
    current before every command, running this verb's work frozen and
    offline (`livery.workshop._reconcile.apply`). Judging the tracked
    files stays the drift check's.

    A frozen sync reads the receipts first
    (`livery.workshop._reconcile.current`). When the environment, the
    tools and the delivered files all match them, its local steps have
    nothing to do and are skipped, and nothing is printed, so the hook
    costs a current checkout those reads and nothing else. A plain sync
    renders and installs again regardless, since a fragment edit is in
    no receipt; the tools' supply alone reads its receipts in every
    mode (`livery.workshop._tool_tasks.sync_tools`).

    A checkout the first act moved holds code this process has not
    loaded, so the rest of the sync is handed to a fresh process on
    that code; the handoff is named, and a process that cannot be
    started continues on the loaded code and says so. An extension the
    workspace lists that the command started without is mounted the
    same way before anything renders or locks: a sync never renders
    without one. A newly listed extension is installed first, the way
    the workspace resolves it: the sync writes the project file alone,
    whose dev group then names the extension's distribution, and runs
    ``uv sync``, which locks and installs through the file's
    ``[tool.uv.sources]`` and indexes. So an extension the workspace
    sources from a path or from git installs from there. When no
    installed distribution declares the extension even then, the sync
    refuses, naming the extension and the list that brings it. Before
    that refusal, and when the install fails, it puts the project file,
    its receipt and ``uv.lock`` back as they were. A ``uv sync`` that
    moves or removes the distribution of the workshop, or of an
    extension the command mounted, hands the rest of the sync over the
    same way, before anything reads it again: this process found it
    where the install no longer puts it. A handoff that cannot start
    then refuses, and the next sync completes.

    Shell completion answers from a manifest this command wrote as it
    started, from what was installed then. A sync that changed the
    distributions the environment installs, run by a person at a
    terminal, starts the detached rebuild of that manifest for the
    directory the command was typed in
    ([livery.footman.refresh_completion][]), so the next Tab there
    offers the tasks an installed extension brings. A sync that changed
    nothing installed starts nothing, and so does one no person is
    there for, in CI or under `--no-input`. A rebuild that cannot
    start leaves the sync's outcome as it is.

    Returns:
        Whether the local steps ran. A frozen sync of a current
        checkout returns False.
    """
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    tool_names = tuple(
        dict.fromkeys(part.strip() for part in tools.split(",") if part.strip())
    )
    synced = sync_and_compare(
        root,
        frozen=frozen,
        locked=locked,
        offline=offline,
        before_venv=before_venv,
        tools=tool_names,
    )
    if synced.installs_changed:
        footman.refresh_completion(footman.current().invoked_dir or root)
    return synced.ran


class Synced(NamedTuple):
    """What one sync did, as `sync_and_compare` reports it."""

    ran: bool
    """Whether the local steps ran. A frozen sync of a current checkout runs none."""
    installs_changed: bool
    """Whether the installed distributions differ after the sync from before it."""


def sync_and_compare(
    root: Path,
    *,
    frozen: bool = False,
    locked: bool = False,
    offline: bool = False,
    before_venv: bool = False,
    tools: tuple[str, ...] = (),
) -> Synced:
    """Do the sync verb's work on *root*, comparing what is installed before and after.

    `sync_checkout` does the work, and the options mean what they mean
    there. The comparison reads every distribution's name and entry
    points in the environment, so an editable member installed again
    with new entry points counts as a change. A sync whose local steps
    did not run changed nothing, and the environment is not read again.

    Returns:
        Whether the local steps ran, and whether they changed what the
        environment installs.
    """
    from livery.workshop._reconcile import installed_distributions

    before = installed_distributions(root)
    ran = sync_checkout(
        root,
        frozen=frozen,
        locked=locked,
        offline=offline,
        before_venv=before_venv,
        tools=tools,
    )
    return Synced(ran, ran and installed_distributions(root) != before)


def sync_checkout(
    root: Path,
    *,
    frozen: bool = False,
    locked: bool = False,
    offline: bool = False,
    before_venv: bool = False,
    tools: tuple[str, ...] = (),
) -> bool:
    """Do the sync verb's work on the workspace at *root*; whether the local steps ran.

    [livery.workshop._sync.sync][] runs it on the workspace above its
    task's directory; the options mean what they mean there. The
    per-command hook ([livery.workshop._reconcile.apply][]) runs it
    frozen and offline on the root it found, as a plain call and never
    as a call of the verb: a task called from a hook resolves its own
    directory, which can lie outside *root*, and its row joins the
    run's report, where its failure would fail the command the hook
    must never stop.

    Returns:
        Whether the local steps ran. A frozen sync of a current
        checkout returns False.

    Raises:
        Failed: naming what stopped the sync, a stale lock under
            *locked* or a listed extension this process cannot mount.
        RunFailed: when a command one of the steps runs exits non-zero.
    """
    from livery.workshop._entry import deferred_sync, skip_tools, sync_tools_subset
    from livery.workshop._windows_drive import report_drives

    if before_venv:
        # A CI job's first sync: its log then says which filesystem it ran on.
        for line in report_drives((root, footman.data_dir())):
            print(line)
    tool_subset = tools or sync_tools_subset()
    omit_tools = not tools and skip_tools()
    only_before_venv = before_venv or deferred_sync()
    deferred_locks: list[WorkspaceLock] = []
    if locked:
        # Refused before anything runs, naming the lock and the sync that
        # writes it: uv's own refusal would name uv's command instead.
        with _defer_undeployed_tool_locks() as deferred_locks:
            problems = (
                stale_locks(root, skip_tool_lock=True)
                if omit_tools
                else stale_locks(root)
            )
        if problems:
            fail(
                "--locked: "
                + "; ".join(problems)
                + f". `{footman.prog()} sync` writes the locks; commit them"
            )
    # Neither mode changes what a commit holds.
    local_only = locked or frozen
    # Each phase is a step: a receipt line with its duration, a row in
    # --json, a slice in a profile, and a unit parallel() could schedule
    # where two were independent. They are not yet: the fetch moves the
    # checkout before anything renders, the delivery writes the conan
    # workspace file the tools' build reads, the tools come before uv's
    # build, and the last delivery and the generated files read the locks
    # both halves just wrote.
    fetched = False
    mirrored: tuple[str, ...] | None = None
    if not local_only and not offline and git.has_commits(root):
        mirrored = _mirrored(root)
        fetched = fetch_origin(root, mirrored)()
    if not local_only and not git.has_commits(root):
        print("  no git history here: nothing to bring current")
    elif not local_only:
        # Offline, the remote-tracking refs the last fetch left are what
        # the checkout holds: the bring-current reads them and fetches nothing.
        moved = bring_checkout_current(root, fetched=fetched or offline)()
        if moved is not None:
            continue_on_moved_code(root, *moved)
    # Before anything renders or locks: a listed extension the mount
    # found missing would count as withdrawn, and its files and its
    # tools would go.
    require_mounted(
        root,
        _uv_flags(frozen=frozen, locked=locked, offline=offline),
        install=not local_only,
    )
    # Before anything discovers packages: a removed package's leftover
    # directory refuses discovery until it goes.
    for line in sweep_residue(root):
        print(line)
    # The receipts say what the machine holds against the locks and the
    # delivery. A frozen sync matches the machine to them and nothing
    # else, so when every receipt matches its local steps have nothing
    # to do and are skipped, silently: the per-command hook runs this
    # form before every command. A plain sync renders again regardless,
    # since a fragment edit is in no receipt. A receipt that cannot be
    # read is off: the steps rewrite it.
    from livery.workshop._reconcile import current, record_receipt

    try:
        why = current(root)
    except Exception as error:
        why = f"the receipts could not be read ({error})"
    skipped = frozen and not why
    # Offline touches no network: the mirror the last fetch took stands.
    if offline:
        if not skipped:
            print("  store: not fetched (--offline); the last snapshot stands")
    elif mirrored is None or _mirrored(root) != mirrored:
        # The fetch above named the series declared before the mount. An
        # extension the mount installed keeps series that fetch could
        # not name, so the mirror is taken again, and only then.
        fetch_store_mirror(root)()
    if skipped:
        return False
    if frozen:
        print(f"  {why}; syncing from what the machine holds")
    sync_workspace_files(root, local_only=local_only)()
    pre_uv_tools, skip_pre_uv_tools = (
        (tool_subset, True) if omit_tools else _pre_uv_tool_subset(root, tool_subset)
    )
    sync_locked_tools(
        root,
        frozen=frozen or locked,
        offline=offline,
        tools=pre_uv_tools,
        skip=skip_pre_uv_tools,
    )()
    # Enter the newly materialised environment into this task's environment before
    # prepare_installs (e.g. before-venv providers) and uv_sync (native builds)
    # spawn tools.
    from livery.workshop._env_tasks import apply_entry

    ctx = footman.current()
    apply_entry(root, ctx.env if ctx.in_task else os.environ)
    if locked and deferred_locks:
        post_problems: list[str] = []
        for handler in deferred_locks:
            post_problems.extend(handler.stale(root))
        if post_problems:
            fail(
                "--locked: "
                + "; ".join(post_problems)
                + f". `{footman.prog()} sync` writes the locks; commit them"
            )
    prepare_installs(root, offline=offline, before_venv=only_before_venv)()
    shifted = uv_sync(root, _uv_flags(frozen=frozen, locked=locked, offline=offline))()
    # Before anything reads an extension again: one the install moved is
    # no longer where this process found it.
    continue_on_moved_extensions(root, shifted)
    if not omit_tools:
        _refresh_env_tools(
            root,
            frozen=frozen or locked,
            offline=offline,
            tools=tool_subset,
        )
    deliver_files(root, local_only=local_only)()
    if not local_only:
        if not git.is_sparse_checkout(root) and (root / "workshop.toml").is_file():
            from livery.workshop._queries import WORKSPACE_LOCKS, answer

            for handler in answer(root, WORKSPACE_LOCKS):
                handler.write(root, offline=offline)
        from livery.workshop._forge_config import refresh_forge_config

        pin = refresh_forge_config(root, offline=offline)
        if pin is not None:
            print(
                f"  workshop-config: {pin['forge']}/{pin['owner']}/workshop-config"
                f" @ {pin['sha'][:12]}"
            )
        write_generated(root)()
    # The receipt records this sync, so the next command's sync
    # compares instead of syncing again.
    record_receipt(root)
    return True


_DEFERRED_TOOL_LOCKS: list[WorkspaceLock] | None = None


@contextlib.contextmanager
def _defer_undeployed_tool_locks() -> Generator[list[WorkspaceLock]]:
    """Capture tool-backed lock handlers whose tools are not yet deployed."""
    global _DEFERRED_TOOL_LOCKS
    previous = _DEFERRED_TOOL_LOCKS
    deferred: list[WorkspaceLock] = []
    _DEFERRED_TOOL_LOCKS = deferred
    try:
        yield deferred
    finally:
        _DEFERRED_TOOL_LOCKS = previous


def _workspace_locks_with_tools(
    root: Path,
) -> tuple[tuple[WorkspaceLock, tuple[str, ...]], ...]:
    """Return workspace lock handlers paired with their owning extension's tools."""
    from livery.workshop._extensions import installed_declaration
    from livery.workshop._queries import WORKSPACE_LOCKS, QueryError, answers

    try:
        by_ext = answers(root, WORKSPACE_LOCKS)
    except QueryError:
        return ()
    found: list[tuple[WorkspaceLock, tuple[str, ...]]] = []
    for ext, handlers in by_ext.items():
        decl = installed_declaration(ext)
        ext_tools = tuple(decl.tools) if decl is not None and decl.tools else ()
        for handler in handlers:
            found.append((handler, ext_tools))
    return tuple(found)


def stale_locks(root: Path, *, skip_tool_lock: bool = False) -> list[str]:
    """What is not current about *root*'s locks; empty when both are.

    The two locks `sync --locked` refuses on: `uv.lock` against the
    project's declarations (``uv lock --check``) and `toolroom.lock`
    against its sites. A workspace without a lock has nothing here to
    judge. The installed plugins are read again first, since a sync in
    another process may have moved them under this one.
    """
    import livery.tools as tools
    from livery.footman import rescan_entry_points
    from livery.toolroom import LOCK_FILE
    from livery.workshop._tools import lock_is_current

    problems: list[str] = []
    if (root / "uv.lock").is_file() and not git.is_sparse_checkout(root):
        result = tools.uv.opts(cwd=root, nofail=True, recorded=False)("lock", "--check")
        if result.code != 0:
            said = [
                line.strip()
                for line in (result.stderr or result.stdout).splitlines()
                if line.strip()
            ]
            if any("needs to be updated" in line for line in said):
                problems.append(
                    "uv.lock is not current: the declarations moved past it"
                )
            else:
                # Not a verdict on the lock: uv could not resolve to
                # compare (no network, an index refused), in its words.
                error = next((line for line in said if line.startswith("error")), "")
                problems.append(
                    "uv.lock could not be checked"
                    + (f" ({error or said[-1]})" if said else "")
                )
    if not skip_tool_lock and (root / LOCK_FILE).is_file():
        # A plugin's tools are read through its installed metadata. A
        # member stamped to a new version and synced by any command in
        # this checkout moves to a new dist-info directory, and an entry
        # point scanned before the move then names no distribution, which
        # drops its plugin's tools. The release train makes this check
        # half an hour after its scan.
        rescan_entry_points()
        current, why = lock_is_current(root)
        if not current:
            problems.append(f"{LOCK_FILE} is not current ({why})")
    if not git.is_sparse_checkout(root) and (root / "workshop.toml").is_file():
        from livery.workshop._phases import _sync_tools_omitted
        from livery.workshop._tools import try_deployed_tool

        for handler, ext_tools in _workspace_locks_with_tools(root):
            if ext_tools and _sync_tools_omitted(ext_tools):
                continue
            if (
                _DEFERRED_TOOL_LOCKS is not None
                and ext_tools
                and any(try_deployed_tool(root, t) is None for t in ext_tools)
            ):
                try:
                    problems.extend(handler.stale(root))
                except Failed as exc:
                    if "is not on PATH: it is a tool of the store" in str(exc):
                        _DEFERRED_TOOL_LOCKS.append(handler)
                        continue
                    raise
                continue
            problems.extend(handler.stale(root))
    return problems


def sweep_residue(root: Path) -> list[str]:
    """Remove what removed packages left under ``packages/``; the lines.

    A directory under ``packages/`` without a ``workshop.toml`` goes
    when git tracks nothing under it and every file it holds is one git
    ignores: the leftovers of a package the checkout moved past the
    removal of ([livery.workshop._packages.Leftover][]). A directory
    holding a file git neither tracks nor ignores, or a machine secret,
    is named and kept; one where git tracks a file is a package missing
    its contract, which discovery refuses by name. Says nothing when
    there is nothing to sweep.
    """
    import shutil

    from livery.workshop._packages import (
        RESIDUE,
        SECRET,
        UNKNOWN,
        UNTRACKED,
        _root_is_package_predicate,  # pyright: ignore[reportPrivateUsage]
        leftover,
        package_directories,
    )

    is_pkg = _root_is_package_predicate(root)
    lines: list[str] = []
    for directory in package_directories(root):
        if (directory / "workshop.toml").is_file() or (
            is_pkg is not None and is_pkg(directory)
        ):
            continue
        found = leftover(root, directory)
        name = directory.relative_to(root).as_posix()
        shown = ", ".join(found.paths[:3]) + (
            f" and {len(found.paths) - 3} more" if len(found.paths) > 3 else ""
        )
        if found.state == RESIDUE:
            try:
                shutil.rmtree(directory)
            except OSError as error:
                lines.append(
                    f"  {name}: what a removed package left behind could not be"
                    f" removed ({error}); delete the directory by hand"
                )
                continue
            lines.append(
                f"  {name}: removed {len(found.paths)} ignored file(s) a removed"
                " package left behind"
            )
        elif found.state == UNTRACKED:
            lines.append(
                f"  {name}: no workshop.toml, and it holds files git neither tracks"
                f" nor ignores ({shown}); kept"
            )
        elif found.state == SECRET:
            lines.append(
                f"  {name}: no workshop.toml, and it holds a machine secret no"
                f" checkout restores ({shown}); kept: move the secret out, then"
                " delete the directory"
            )
        elif found.state == UNKNOWN:
            lines.append(
                f"  {name}: no workshop.toml, and git could not say what it holds"
                f" ({found.reason}); kept"
            )
    return lines


def mirror_stamp_path(root: Path, *, base: str = "main") -> Path | None:
    """Path holding the last ``origin/<base>`` SHA mirrored into the desk store."""
    from livery.workshop._sweep import _common_git_dir

    common = _common_git_dir(root)
    if common is None:
        return None
    eff_base = base or "main"
    name = (
        "store-mirror-main-sha"
        if eff_base == "main"
        else f"store-mirror-{git.slug(eff_base)}-sha"
    )
    return common / "workshop" / name


def _record_mirror_stamp(root: Path, *, base: str = "main") -> None:
    """Stamp ``origin/<base>`` after a successful desk store mirror fetch."""
    eff_base = base or "main"
    with contextlib.suppress(git.GitError, OSError):
        origin_sha = git.remote_head(root, eff_base)
        if not origin_sha:
            return
        stamp = mirror_stamp_path(root, base=eff_base)
        if stamp is None:
            return
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(f"{origin_sha}\n", encoding="utf-8")


def ensure_fresh_desk_mirror(root: Path, *, base: str = "main") -> bool:
    """Refresh the desk state-store mirror when ``origin/<base>`` moved ahead.

    Returns ``True`` when a refresh fetch ran and succeeded, and ``False``
    when the mirror is already current, unavailable, or skipped (CI/dry-run).
    """
    from livery.workshop._ci_context import run_context

    if (
        footman.dry_run()
        or os.environ.get("CI")
        or run_context() is not None
        or not (root / ".git").exists()
    ):
        return False
    eff_base = base or "main"
    try:
        origin_sha = git.remote_head(root, eff_base)
    except git.GitError:
        return False
    if not origin_sha:
        return False
    stamp = mirror_stamp_path(root, base=eff_base)
    if stamp is None:
        return False
    with contextlib.suppress(OSError):
        if stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == origin_sha:
            return False
    lines = fetch_store_lines(root)
    ok = not any("not fetched" in line for line in lines)
    if ok and eff_base != "main":
        _record_mirror_stamp(root, base=eff_base)
    for line in lines:
        print(line)
    return ok


def fetch_store_lines(root: Path) -> list[str]:
    """Mirror the store's row series into the checkout; the line to print.

    The mirror is what a machine's ``check`` reads
    ([livery.git.fetched_snapshot][]): the remote row series the
    workspace declares ([livery.workshop._series.mirrored_series][]),
    never a keyed family, so a sync or a start refreshes it while it
    has the network. A fetch that fails prints its reason and stops
    nothing: the gate falls open on a store it cannot read, and the
    last mirror stands.
    """
    from livery.git import fetch_store
    from livery.workshop._series import mirrored_prefixes

    fetched = fetch_store(
        state_store(root),
        series=_mirrored(root),
        prefixes=mirrored_prefixes(root),
    )
    if not fetched.why:
        _record_mirror_stamp(root)
    return store_lines(fetched)


def _mirrored(root: Path) -> tuple[str, ...]:
    """The series a sync mirrors: the remote row series *root* declares now."""
    from livery.workshop._series import mirrored_series

    return mirrored_series(root)


def store_lines(fetched: Fetched) -> list[str]:
    """The line `fetch_store`'s answer prints: what the mirror holds and what moved."""
    if fetched.why:
        return [
            f"  store: origin's state store not fetched ({fetched.why}); the last"
            " snapshot stands"
        ]
    if not fetched.changed:
        return ["  store: up to date"]
    return [f"  store: {fetched.changed} ref(s) changed, {fetched.held} mirrored"]


def _fetch_origin(root: Path, series: tuple[str, ...]) -> bool:
    """One round trip: origin's heads for the bring-current, the series for the gate.

    Mirrors *series* and prints the store's line. Returns whether the
    fetch succeeded, so the bring-current knows origin's heads are
    fresh; after a failed fetch it fetches for itself and fails in its
    own words.
    """
    from livery.git import fetch_store
    from livery.workshop._series import mirrored_prefixes

    fetched = fetch_store(
        state_store(root),
        series=series,
        prefixes=mirrored_prefixes(root),
        branches=True,
    )
    if not fetched.why:
        _record_mirror_stamp(root)
    for line in store_lines(fetched):
        print(line)
    return not fetched.why


def _bring_checkout_current(root: Path, *, fetched: bool) -> tuple[str, str]:
    """Bring the checkout current; HEAD before and after, for the handoff."""
    before = git.head_sha(root)
    bring_current(root, interactive=footman.attended(), fetched=fetched)
    return before, git.head_sha(root)


def _fetch_store_mirror(root: Path) -> None:
    for line in fetch_store_lines(root):
        print(line)


def _sync_workspace_files(root: Path, *, local_only: bool) -> None:
    for line in sync_workspace(root, local_only=local_only):
        print(line)


def _pre_uv_tool_subset(
    root: Path, requested: tuple[str, ...]
) -> tuple[tuple[str, ...], bool]:
    """Defer ``env``-mode tools until after ``uv sync`` when ``.venv`` is stale.

    Returns ``(effective_tools, skip_all)`` so ``sync_locked_tools`` supplies
    store tools needed before ``uv sync`` without probing ``.venv`` binaries
    that ``uv sync`` is about to install or upgrade.
    """
    from livery.toolroom import LOCK_FILE
    from livery.workshop._reconcile import (
        manifests_digest,
        manifests_receipt_path,
        receipt_path,
    )
    from livery.workshop._tools import (
        _env_group_specs,
        _norm_dist,
        _req_dist_name,
        this_host,
        try_current_lock,
    )

    if not (root / LOCK_FILE).is_file():
        return requested, False
    uv_lock = root / "uv.lock"
    venv_stale = not (root / ".venv").is_dir()
    if not venv_stale and uv_lock.is_file():
        rec = receipt_path(root)
        if not rec.is_file() or rec.read_bytes() != uv_lock.read_bytes():
            venv_stale = True
    if not venv_stale:
        mrec = manifests_receipt_path(root)
        if mrec.is_file() and mrec.read_text("utf-8") != manifests_digest(root):
            venv_stale = True
    if not venv_stale:
        return requested, False
    lock, _ = try_current_lock(root)
    if lock is None:
        return requested, False
    here = lock.on_host(this_host())
    candidates = (
        tuple(name for name in requested if name in here) if requested else here
    )
    env_dists = {
        dist
        for _group, spec in _env_group_specs(root)
        if (dist := _req_dist_name(spec))
    }

    def _is_env(name: str) -> bool:
        return lock.tools[name].env or _norm_dist(name) in env_dists

    if not any(_is_env(name) for name in candidates):
        return requested, False
    non_env = tuple(name for name in candidates if not _is_env(name))
    if not non_env:
        return (), True
    return non_env, False


def _refresh_env_tools(
    root: Path,
    *,
    frozen: bool,
    offline: bool,
    tools: tuple[str, ...] = (),
) -> None:
    """Sync ``env``-mode lock versions, receipts, and stubs after ``uv sync``."""
    from livery.toolroom import LOCK_FILE, Env
    from livery.workshop._tool_tasks import _report
    from livery.workshop._tools import (
        current_lock,
        lock_is_current,
        materialise,
        post_sync_tools,
        this_host,
        write_lock,
    )

    if not (root / LOCK_FILE).is_file():
        return
    stubs_needed = False
    if not frozen:
        current, why = lock_is_current(root, offline=offline)
        if not current:
            print(f"  {LOCK_FILE}: {why}; writing it")
            _report(write_lock(root, offline=offline))
            stubs_needed = True
    lock = current_lock(root)
    if lock is None:
        return
    host = this_host()
    here = lock.on_host(host)
    env_names = tuple(
        name for name in here if lock.tools[name].env and (not tools or name in tools)
    )
    if not env_names:
        if stubs_needed:
            for line in post_sync_tools(root, strict=False, offline=offline):
                print(line)
        return
    results = Env.for_project(root).check(lock, host=host, required=env_names)
    stale = tuple(name for name, problem in results.items() if problem)
    if stale:
        done = materialise(root, stale, strict=False, offline=offline)
        for item in done:
            if item.failure:
                print(f"  tools: could not materialise: {item.failure}")
        stubs_needed = True
    if stubs_needed:
        for line in post_sync_tools(root, strict=False, offline=offline):
            print(line)


def _sync_locked_tools(
    root: Path,
    *,
    frozen: bool,
    offline: bool,
    tools: tuple[str, ...] = (),
    skip: bool = False,
) -> None:
    if skip:
        from livery.toolroom import LOCK_FILE
        from livery.workshop._tools import post_sync_tools

        print("  tools: skipped (WORKSHOP_SKIP_TOOLS=1)")
        if (root / LOCK_FILE).is_file():
            for line in post_sync_tools(root, strict=False, offline=offline):
                print(line)
        return
    from livery.workshop._tool_tasks import sync_tools

    if tools:
        sync_tools(root, frozen=frozen, offline=offline, names=tools)
    else:
        sync_tools(root, frozen=frozen, offline=offline)


def _prepare_installs(
    root: Path, *, offline: bool = False, before_venv: bool = False
) -> None:
    # What a member's install needs in place first: the sync phase's
    # steps say what. When before_venv is True (CI setup.sh), only sync
    # steps marked before-venv = true run here; the rest defer until a
    # CI job runs units holding their extension.
    from livery.workshop._entry import native_member_paths, skip_native_sync
    from livery.workshop._lifecycle import sync as sync_phase
    from livery.workshop._packages import discover_packages

    packages = discover_packages(root)
    if git.is_sparse_checkout(root):
        from livery.workshop._sparse import is_package_materialized

        packages = tuple(pkg for pkg in packages if is_package_materialized(pkg))
    if skip_native_sync():
        native_paths = native_member_paths(root)
        if native_paths:
            packages = tuple(pkg for pkg in packages if pkg.path not in native_paths)
    if before_venv:
        sync_phase(packages, root, offline=offline, before_venv=True)
    else:
        sync_phase(packages, root, offline=offline)


_SKIPPED_NATIVE_PTH = "_workshop_skipped_native.pth"


def _sync_skipped_native_pth(root: Path, skipped: tuple[str, ...]) -> None:
    """Expose ``src/`` of skipped native members in ``.venv`` for static checkers."""
    from livery.workshop._packages import discover_packages

    sites = [
        *(root / ".venv").glob("lib/python*/site-packages"),
        *(root / ".venv").glob("Lib/site-packages"),
    ]
    if not sites:
        return
    src_paths: list[str] = []
    if skipped:
        skipped_set = frozenset(skipped)
        src_paths = [
            (pkg.directory / "src").resolve().as_posix()
            for pkg in discover_packages(root)
            if pkg.name in skipped_set and (pkg.directory / "src").is_dir()
        ]
    body = "".join(f"{line}\n" for line in src_paths)
    for site in sites:
        pth = site / _SKIPPED_NATIVE_PTH
        if body:
            pth.write_text(body, encoding="utf-8")
        else:
            pth.unlink(missing_ok=True)


def _uv_sync(root: Path, flags: tuple[str, ...]) -> tuple[str, ...]:
    """Run ``uv sync``; of the base and the installed set, those whose place it changed.

    A place is where this process reads the base or an extension and
    where the environment installs it (`install_places` in the
    extensions module): one whose place differs after the install is
    one the install moved or removed.
    """
    from livery.footman import rescan_entry_points
    from livery.workshop._entry import (
        SKIP_NATIVE_SYNC_VAR,
        native_members,
        skip_native_sync,
    )
    from livery.workshop._extensions import (
        install_places,
        stack_names,
        support_places,
    )
    from livery.workshop._uv import run_uv

    skipped: tuple[str, ...] = ()
    extra_flags: tuple[str, ...] = ()
    if skip_native_sync():
        skipped = native_members(root)
        if skipped and git.is_sparse_checkout(root):
            from livery.workshop._sparse import materialized_packages

            mat_names = {pkg.name for pkg in materialized_packages(root)}
            skipped = tuple(name for name in skipped if name in mat_names)
        if skipped:
            extra_flags = tuple(
                arg for name in skipped for arg in ("--no-install-package", name)
            )
            print(
                f"  sync: skipping native build(s) ({', '.join(skipped)})"
                f" ({SKIP_NATIVE_SYNC_VAR}=1)"
            )
    before = {**install_places(stack_names(root)), **support_places()}
    run_uv("sync", *flags, *extra_flags, root=root)
    _sync_skipped_native_pth(root, skipped)
    # The install moves a member stamped to another version to a new
    # dist-info directory, and an entry point scanned before the move
    # names no distribution after it. Every reader that follows, the
    # deliver step first, reads the installed metadata as it now is.
    rescan_entry_points()
    after = {**install_places(before), **support_places()}
    return tuple(name for name, place in before.items() if after.get(name) != place)


def _deliver_files(root: Path, *, local_only: bool) -> None:
    from livery.workshop._shipped_files import deliver

    for line in deliver(root, local_only=local_only):
        print(line)


def _write_generated(root: Path) -> None:
    from livery.workshop._ci_generate import disabled_deploy_jobs
    from livery.workshop._templates import apply_generated

    skipped = disabled_deploy_jobs(root)
    if skipped:
        print(
            f"  ci: skipping deploy job(s) {', '.join(skipped)} ([ci] deploy = false)"
        )
    for path in apply_generated(root):
        print(f"  generated: {path}")


# The sync's phases as steps, live: each prints its own lines as it goes
# and earns a receipt with its duration, a row in --json and a slice in a
# profile. A phase's title is what every one of those shows.
fetch_origin = step(_fetch_origin, title="fetch origin").opts(capture=False)
bring_checkout_current = step(_bring_checkout_current, title="bring current").opts(
    capture=False
)
fetch_store_mirror = step(_fetch_store_mirror, title="fetch store").opts(capture=False)
sync_workspace_files = step(_sync_workspace_files, title="sync workspace").opts(
    capture=False
)
sync_locked_tools = step(_sync_locked_tools, title="sync tools").opts(capture=False)
prepare_installs = step(_prepare_installs, title="prepare install").opts(capture=False)
uv_sync = step(_uv_sync, title="uv sync").opts(capture=False)
deliver_files = step(_deliver_files, title="deliver").opts(capture=False)
write_generated = step(_write_generated, title="generated").opts(capture=False)


def materialise_tools(
    root: Path, *, offline: bool = False, names: tuple[str, ...] = ()
) -> list[str]:
    """Supply every locked tool (or *names* alone) through the store; the lines.

    The bundle the sites require, materialised as `fm sync` and
    `fm toolroom.sync` enter the environment, and the stubs the
    checkers read written after it: a checkout with no `toolroom.lock`
    yet has nothing to materialise and says so. *offline* supplies from
    the machine's store and its sources alone. When *names* is non-empty,
    only those tools (present for this host) are materialised and
    workspace-wide tool stubs are skipped.
    """
    from livery.toolroom import LOCK_FILE
    from livery.workshop._tools import (
        current_lock,
        materialise,
        post_sync_tools,
        this_host,
    )

    lock = current_lock(root)
    if lock is None:
        return [f"  tools: no {LOCK_FILE}; `{footman.prog()} toolroom.lock` writes one"]
    if names:
        on_host = set(lock.on_host(this_host()))
        scoped = tuple(name for name in names if name in on_host)
        if not scoped:
            return [
                "  tools: up to date",
                *post_sync_tools(root, strict=False, offline=offline),
            ]
        done = materialise(root, scoped, strict=False, offline=offline)
    else:
        done = materialise(root, strict=False, offline=offline)
    supplied = [m for m in done if m.receipt is not None]
    installed = [m.receipt.tool for m in supplied if m.installed and m.receipt]
    hosted = [
        f"{m.receipt.tool} {m.receipt.answered}".rstrip()
        for m in supplied
        if m.receipt is not None and m.receipt.source == "host"
    ]
    lines = [
        (
            f"  tools: {len(supplied)} receipt(s), installed {', '.join(installed)}"
            if installed
            else "  tools: up to date"
        )
        + (f", from the host: {', '.join(hosted)}" if hosted else ""),
    ]
    lines += [f"  tools: {m.note}" for m in done if m.note]
    lines += [f"  tools: could not materialise: {m.failure}" for m in done if m.failure]
    return lines + post_sync_tools(root, strict=False, offline=offline)


#: The files whose change across a HEAD move leaves the venv behind:
#: the lock, the root manifest, and every member's.
LOCK_FILES = (
    "uv.lock",
    "pyproject.toml",
    "packages/*/pyproject.toml",
    "packages/*/*/pyproject.toml",
)


def match_lock(root: Path, *, since: str) -> None:
    """Match the venv to the lock when HEAD moved across a change to it; say so.

    *since* is the commit HEAD moved from. A merge that changed the
    lock, the root manifest, or a member's manifest leaves the venv
    installed from the old ones (a new entry point the venv never
    learned made the next gate red until a sync); the sync runs here,
    at the verb's end, and the receipts record it, so the next
    command's reconcile finds nothing to do.
    """
    from livery.workshop._reconcile import record_receipt
    from livery.workshop._uv import run_uv

    changed = git.changed_between(root, since, "HEAD", LOCK_FILES)
    if not changed:
        return
    print(f"  matching the lock: the merge changed {', '.join(changed)}")
    run_uv("sync", root=root)
    record_receipt(root)
    print("  matched the lock; the environment agrees with the merge")
