"""The ``commit`` verb: a conventional commit on a proved tree.

Stages the change, derives the scope from the packages it touches,
runs the affected gate first so every commit sits on a proved tree,
validates the subject the way ``submit`` validates a title, and
commits. ``git commit`` keeps working; the verb is the spelling that
never mistypes the scope the release train reads and never commits an
unproved tree.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import livery.footman as footman
from livery import git
from livery.footman import Arg, doc, fail
from livery.workshop import (
    CONVENTIONAL_TITLE_RE as TITLE_RE,
)
from livery.workshop import (
    CONVENTIONAL_TYPES as TYPES,
)
from livery.workshop import workspace_root


def scope_of(root: Path, paths: list[str]) -> str:
    """The scope of a change to *paths*: the packages it touches, by directory.

    Empty when the change touches no package (root files, notes), and
    the subject carries no scope then. Several packages join with a
    comma, the spelling the release train reads. A package whose
    changed paths are only the files the engine composes into it and
    their receipt is left out: a template's change renders into every
    package, and the change's scope is the template's owner, which the
    same change touches. The receipt is read as it stands and as it was
    at HEAD, so a composed file the change removes counts too.
    """
    from livery.workshop import (
        RENDERED_MANIFEST,
        discover_packages,
        read_rendered,
        receipts_from,
    )

    names: set[str] = set()
    for package in discover_packages(root):
        prefix = package.path + "/"
        touched = [path[len(prefix) :] for path in paths if path.startswith(prefix)]
        if not touched:
            continue
        before = git.file_at(root, "HEAD", f"{package.path}/{RENDERED_MANIFEST}")
        composed = {
            RENDERED_MANIFEST,
            *read_rendered(package.directory),
            *receipts_from(before),
        }
        if all(name in composed for name in touched):
            continue
        names.add(package.member)
    return ",".join(sorted(names))


def _run_check() -> None:
    """The reflex before a commit: the affected gate in its fix mode."""
    from livery.git import fetched_snapshot
    from livery.workshop import ONE, proved_decision, state_store
    from livery.workshop import check_workspace as check

    check(fix=True)
    root = workspace_root()
    if root is None:
        return
    with fetched_snapshot(state_store(root)):
        decided = proved_decision(root, run=None, trigger="", shard=ONE)
    if decided is None:
        check(fix=False)
        return
    _ctx_all, decision, _plat = decided
    if any(
        getattr(rec, "fix", None) is not None and why == "no row"
        for rec, _tgt, why in decision.running
    ):
        check(fix=False)


def _merge_message_text(root: Path) -> str:
    """The non-comment text of git's ``MERGE_MSG`` file, or empty if absent."""
    raw_path = git.run(root, "rev-parse", "--git-path", "MERGE_MSG").strip()
    path = Path(raw_path)
    target = path if path.is_absolute() else root / path
    if not target.is_file():
        return ""
    lines = [
        line
        for line in target.read_text(encoding="utf-8").splitlines()
        if not line.startswith("#")
    ]
    return "\n".join(lines).strip()


def _refuse_amend_merged(root: Path, branch: str) -> None:
    """Refuse ``--amend`` when HEAD has already landed on main or a merged PR."""
    head = git.head_sha(root)
    for base_ref in ("origin/main", "main"):
        if git.sha_of(root, base_ref) and git.is_ancestor(root, head, base_ref):
            fail(
                f"cannot amend {head[:8]}: it is already on {base_ref};"
                " create a new commit instead"
            )
    try:
        from livery.extensions.workflow._submit import merged_pull_request
        from livery.workshop import this_repository

        repo = this_repository(root)
        merged = merged_pull_request(repo, root, branch)
    except Exception:
        merged = None
    if merged is not None and (not merged.head_sha or merged.head_sha == head):
        fail(
            f"cannot amend {head[:8]}: PR #{merged.number} already merged it;"
            " start a new branch or create a new commit instead"
        )


def _amended_paths(root: Path, staged: list[str]) -> list[str]:
    """Every path touched by the amended commit (HEAD's own paths + newly staged)."""
    head_paths: list[str] = []
    res = git.call(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")
    if res.code == 0:
        head_paths = [line for line in res.stdout.splitlines() if line]
    return sorted({*head_paths, *staged})


def commit_flow(
    root: Path,
    type: str = "",
    subject: str = "",
    *,
    body: str = "",
    scope: str = "",
    only: str = "",
    breaking: bool = False,
    amend: bool = False,
    check: bool = True,
) -> str:
    """Commit (or amend) the change in *root* as ``type(scope): subject``.

    The verb's act after its argument refusals, which another verb
    calls to commit through the same rules: the balancer's submit
    (`livery.workshop._balance.submit`) among them. Refuses on
    ``main``, on a reserved branch, and with nothing to commit. With
    *amend*, refuses when ``HEAD`` has already landed on ``main`` or
    in a merged pull request; omitting *type* and *subject* keeps
    ``HEAD``'s commit message. With *check* the affected gate runs
    first in its fix mode; a caller whose next step is a gate of the
    same tree passes False. The scope is the packages the staged change
    touches (`scope_of`) unless *scope* gives it; *only* stages those
    comma-separated paths alone; *breaking* marks the break.

    Raises:
        Failed: naming the refusal, or git's words when it refuses the
            commit, the change left staged.
    """
    branch = git.current_branch(root)
    if not branch:
        fail("HEAD is detached: check out a branch first")
    if branch == "main":
        fail(
            f"on main: start a branch first (`{footman.prog()} start"
            " docs/the-plan`, or an issue)"
        )
    if branch.startswith("workflow/"):
        fail(f"{branch} is a reserved branch; its commits are the workflow engine's")
    from livery.workshop import merge_in_progress, prepare_merge_commit

    merging = merge_in_progress(root)
    if amend and merging:
        prog = footman.prog()
        fail(
            f"a merge is in progress: cannot --amend; run `{prog} commit` to"
            f" finish the merge or `{prog} rebase --abort` to cancel"
        )
    if amend:
        _refuse_amend_merged(root, branch)
    if merging:
        _resolved, remaining = prepare_merge_commit(root)
        if remaining:
            listed = ", ".join(remaining)
            prog = footman.prog()
            fail(
                f"merge has unresolved conflicts: {listed}\n"
                f"  resolve the conflict markers and re-run `{prog} commit`"
                f" (or `{prog} rebase --continue`)"
            )
    if check:
        _run_check()
    if only:
        git.run(root, "add", "--", *[p.strip() for p in only.split(",") if p.strip()])
    else:
        git.run(root, "add", "-A")
    staged = [
        line
        for line in git.run(root, "diff", "--cached", "--name-only").splitlines()
        if line
    ]
    rewriting_message = bool(type or subject.strip() or body.strip())
    if not staged and not merging and not (amend and rewriting_message):
        verb = "amend" if amend else "commit"
        fail(
            f"nothing to {verb}: the working tree matches HEAD"
            + (" for the paths named" if only else "")
        )

    if merging and not type and not subject.strip():
        if body.strip():
            merge_msg = _merge_message_text(root)
            args = (
                ["commit", "-m", merge_msg, "-m", body.strip()]
                if merge_msg
                else ["commit", "--no-edit"]
            )
        else:
            args = ["commit", "--no-edit"]
        try:
            git.run(root, *args, env={**os.environ, "GIT_EDITOR": "true"})
        except git.GitError as exc:
            fail(
                "git refused the commit; the change is still staged, so fix the"
                f" cause and re-run:\n{exc}"
            )
        title = git.head_subject(root)
        print(f"  committed {git.head_sha(root)[:8]}: {title}")
        return title

    if amend and not type and not subject.strip():
        if body.strip():
            title = git.head_subject(root)
            args = ["commit", "--amend", "-m", title, "-m", body.strip()]
        else:
            title = git.head_subject(root)
            args = ["commit", "--amend", "--no-edit"]
        try:
            git.run(root, *args)
        except git.GitError as exc:
            fail(
                "git refused the commit; the change is still staged, so fix the"
                f" cause and re-run:\n{exc}"
            )
        print(f"  amended {git.head_sha(root)[:8]}: {title}")
        return title

    given = bool(scope)
    scope_paths = _amended_paths(root, staged) if amend else staged
    scope = scope or scope_of(root, scope_paths)
    title = f"{type}({scope})" if scope else type
    title += ("!" if breaking else "") + f": {subject.strip()}"
    if not TITLE_RE.match(title):
        fail(f"{title!r} is not a conventional subject: type(scope)!: subject")
    args = ["commit", "--amend", "-m", title] if amend else ["commit", "-m", title]
    if body.strip():
        args += ["-m", body.strip()]
    try:
        git.run(root, *args)
    except git.GitError as exc:
        fail(
            "git refused the commit; the change is still staged, so fix the"
            f" cause and re-run:\n{exc}"
        )
    print(
        f"  scope: {scope or 'none'} ({'given' if given else 'from the changed paths'})"
    )
    verb_past = "amended" if amend else "committed"
    print(f"  {verb_past} {git.head_sha(root)[:8]}: {title}")
    return title


@footman.task(serial=True)
def commit(
    type: Arg[str] = "",
    subject: Arg[str] = "",
    body: Annotated[str, doc("the commit body, after the subject")] = "",
    scope: Annotated[
        str, doc("the scope; derived from the changed paths when absent")
    ] = "",
    only: Annotated[
        str, doc("stage these paths alone, comma-separated; everything when absent")
    ] = "",
    breaking: Annotated[
        bool, doc("mark the commit as a break (the ! before the colon)")
    ] = False,
    amend: Annotated[
        bool, doc("amend HEAD instead of creating a new commit (refuses merged HEAD)")
    ] = False,
    check: Annotated[
        bool, doc("run the affected gate first, healing what is mechanical")
    ] = True,
) -> None:
    """Commit the change as ``type(scope): subject`` on a proved tree.

    TYPE is one of the conventional types the release train reads and
    SUBJECT says what the change does. The scope is the packages the
    staged change touches, by directory name, or none for a change
    outside every package; ``--scope`` overrides it. A package whose
    only changes are the files the engine composes into it is left
    out. The affected gate runs first in its fix mode, so mechanical
    findings heal into the commit and nothing unproved is committed;
    ``--no-check`` skips it. Pass ``--amend`` to fold staged edits
    into ``HEAD`` (keeping its message when TYPE and SUBJECT are
    omitted, or rewriting it when given); amending a commit already
    landed on ``main`` or in a merged pull request is refused.
    Everything is staged unless ``--only`` names the paths. Refuses on
    ``main``, on a reserved branch, and with nothing to commit.
    """
    root = workspace_root()
    from livery.workshop import merge_in_progress

    merging = root is not None and merge_in_progress(root)
    if amend:
        if merging:
            prog = footman.prog()
            fail(
                f"a merge is in progress: cannot --amend; run `{prog} commit` to"
                f" finish the merge or `{prog} rebase --abort` to cancel"
            )
        if (type or subject.strip()) and type not in TYPES:
            fail(
                f"the type is one of {', '.join(TYPES)}:"
                f' `{footman.prog()} commit --amend feat "the subject"`'
            )
        if type and not subject.strip():
            fail("name the subject: what the change does, in the imperative")
        if (scope or breaking) and not (type and subject.strip()):
            fail("--scope and --breaking require type and subject when amending")
    elif merging:
        if (type or subject.strip()) and type not in TYPES:
            fail(
                f"the type is one of {', '.join(TYPES)}:"
                f' `{footman.prog()} commit feat "the subject"`'
            )
        if type and not subject.strip():
            fail("name the subject: what the change does, in the imperative")
        if (scope or breaking) and not (type and subject.strip()):
            fail(
                "--scope and --breaking require type and subject when finishing a merge"
            )
    else:
        if type not in TYPES:
            fail(
                f"the type is one of {', '.join(TYPES)}:"
                f' `{footman.prog()} commit feat "the subject"`'
            )
        if not subject.strip():
            fail("name the subject: what the change does, in the imperative")
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    commit_flow(
        root,
        type,
        subject,
        body=body,
        scope=scope,
        only=only,
        breaking=breaking,
        amend=amend,
        check=check,
    )
