"""``workflow.update``: the update driver on the engine.

``workflow.update [names...]`` brings dependencies current in both of
their homes, the lock for external dependencies and the floors for
workspace siblings, which the lock cannot move because they resolve
from source; bare ``workflow.update`` runs it for every dependency. The
extensions are dependencies like any other: the update installs what
the lock moved to and writes the files the new wheels compose, so a new
workshop and its files arrive in one pull request.

An update prepared while a release flies parks unarmed and waits,
watching the releases; when the last completes it re-runs itself,
picking up the fresh floors, and arms. Ctrl-C is safe: re-entry is
the same state machine. A non-interactive run waits bounded, then
parks at exit 0 with the same prose, parked is the verb having done
its job.
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import livery.footman as footman
import livery.tools as tools
from livery import git
from livery.extensions.workflow._update import bump_floors
from livery.extensions.workflow._workflow_engine import (
    PARKS_UPDATES,
    Submission,
    run_workflow,
)
from livery.extensions.workflow._workflow_state import (
    WorkflowKind,
    workflow_states,
)
from livery.extensions.workflow._workflow_tasks import workflow
from livery.footman import doc, fail
from livery.forge import Repository
from livery.workshop import TRIGGER_VARIABLE, discover_packages, run_uv

#: How long a non-interactive parked update waits before exit 0.
BOUNDED_WAIT = 15 * 60
WAIT_POLL = 15

#: The loop guard for the fresh-interpreter resubmit.
_REEXEC_FLAG = "WORKSHOP_UPDATE_REEXEC"

#: Preserves ``allow_red_pr`` across a fresh-interpreter ``_reexec()``.
_ALLOW_RED_ENV = "WORKSHOP_UPDATE_ALLOW_RED"

#: Trailer recorded on commits whose gate failed in unattended mode.
GATE_FAILED_TRAILER = "Gate-Status: failed"

_GATE_FAIL_MARKERS = ("FAIL ", "error:", "Failed:", "drift.check")

_APPLY_PROJECT_SCRIPT = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "import livery.workshop._mount  # noqa: F401\n"
    "from livery.workshop import apply_project\n"
    "root = Path.cwd()\n"
    "changed: list[str] = []\n"
    "if (root / 'toolroom.lock').is_file():\n"
    "    from livery.workshop._tools import has_index, lock_is_current, write_lock\n"
    "    if has_index(root) and not lock_is_current(root)[0]:\n"
    "        write_lock(root)\n"
    "        changed.append('toolroom.lock')\n"
    "changed.extend(apply_project(root))\n"
    "Path(sys.argv[1]).write_text(\n"
    "    json.dumps(list(dict.fromkeys(changed))),\n"
    "    encoding='utf-8',\n"
    ")\n"
)


@dataclass(frozen=True)
class GateResult:
    """Outcome of running ``fm check --fix`` over an update branch."""

    ok: bool
    code: int
    summary: tuple[str, ...] = ()
    tail: str = ""


class UpdateDriver:
    """One update flavor's driver for the shared engine."""

    kind = WorkflowKind.UPDATE
    members: tuple[str, ...] = ()
    #: An update returns once its pull request is armed; nothing waits on it.
    watch: float = 0.0

    def __init__(
        self,
        root: Path,
        flavor: str,
        *,
        armed: bool,
        names: tuple[str, ...] = (),
        refresh: bool = False,
        allow_red_pr: bool = False,
    ) -> None:
        self._root = root
        self._names = names
        self._refresh = refresh
        self._allow_red_pr = allow_red_pr or bool(os.environ.get(_ALLOW_RED_ENV))
        self._allow_args: tuple[str, ...] = ()
        self.name = f"update/{flavor}"
        self.armed = armed
        self.rebased = False
        self.obsolete = False

    @property
    def branch(self) -> str:
        return f"workflow/{self.name}"

    @property
    def base(self) -> str:
        return "main"

    def discard(self) -> None:
        """Refuse: an update has no release set, so nothing makes it stale.

        Only a release's moved set re-derives; an update behind its
        base merges the base in instead.
        """
        fail(f"{self.name} never re-derives: an update has no release set")

    def prepare(self) -> Submission | None:
        """Do the flavor's work, or resume what a killed run committed.

        Committed-but-unsubmitted work on the branch is submitted as
        it stands, redoing nothing: every subject on the branch is the
        driver's own conventional ``chore:`` line, so resuming is
        safe; a foreign subject stops with the options, someone's
        hand-made commits are not silently shipped. A *refresh*
        driver (the re-run after a parked update's releases finish)
        runs the work again on the branch instead, so the floors
        those releases earned land as a second commit.
        """
        root = self._root
        resumed = False
        if git.current_branch(root) == self.branch or git.local_branch_exists(
            root, self.branch
        ):
            if git.current_branch(root) != self.branch:
                git.switch(root, self.branch)
            subjects = git.subjects_ahead(root, self.base)
            if subjects:
                # A "Merge " subject is the engine's own MERGE_DEFAULT
                # bringing the base in, never someone's hand-made work.
                foreign = [
                    s
                    for s in subjects
                    if not s.startswith("chore:") and not s.startswith("Merge ")
                ]
                if foreign:
                    listed = "\n".join(f"    {s}" for s in foreign)
                    fail(
                        "the update branch carries commits this driver did"
                        f" not make:\n{listed}\n  submit them yourself with"
                        f" `{footman.prog()} submit`, or abort the update with"
                        f" `{footman.prog()} workflow.abort {self.name}` and"
                        " start over."
                    )
                if not self._refresh:
                    print("  resuming the committed update from its branch")
                    return _submission_from_head(root, subjects[-1])
                behind = False
                with contextlib.suppress(git.GitError):
                    behind = bool(git.behind_base(root, self.base))
                if behind:
                    git.reset_hard(root, f"origin/{self.base}")
                    self.rebased = True
                    resumed = False
                else:
                    resumed = True
        elif self.branch in git.remote_branches(root, ""):
            # The engine returns to the branch it started from and
            # drops the local copy once the pull request holds the
            # branch, so a re-run resumes from origin's copy.
            git.fetch(root)
            git.run(root, "checkout", "-b", self.branch, f"origin/{self.branch}")
            return self.prepare()
        else:
            git.create_branch(root, self.branch)
        toolchain_before = _locked_workshop(self._root)
        self._allow_args = ()
        notes = self._work()
        # The new wheels ship the files they compose: install them, then
        # write those files from a fresh interpreter running the synced
        # venv so new extensions' queries and templates resolve cleanly.
        pyproject_path = self._root / "pyproject.toml"
        pyproject_before = (
            pyproject_path.read_bytes() if pyproject_path.is_file() else None
        )
        run_uv("sync", *self._allow_args, root=self._root)
        composed = list(run_apply_project(self._root))
        pyproject_after = (
            pyproject_path.read_bytes() if pyproject_path.is_file() else None
        )
        if pyproject_after != pyproject_before:
            # apply_project rewrote pyproject.toml (for example migrating
            # [dependency-groups] dev or [tool.uv.exclude-newer-package]):
            # re-lock, re-sync, and re-compose once so uv.lock matches.
            run_uv("lock", root=self._root)
            run_uv("sync", root=self._root)
            for path in run_apply_project(self._root):
                if path not in composed:
                    composed.append(path)
        notes += [f"composed: {path}" for path in composed]

        def _finish_clean() -> Submission | None:
            if resumed:
                # A refresh with nothing new: the committed work stands.
                subjects = git.subjects_ahead(root, self.base)
                return _submission_from_head(root, subjects[-1])
            if self.rebased:
                self.obsolete = True
            git.switch(root, self.base)
            git.delete_branch(root, self.branch)
            return None

        if git.is_clean(root):
            return _finish_clean()
        verdict = run_gate(self._root, allow_red=self._allow_red_pr)
        if git.is_clean(root):
            return _finish_clean()
        git.run(root, "add", "-A")
        if git.call(root, "diff", "--cached", "--quiet").code == 0:
            return _finish_clean()
        title = f"chore: {self.name.replace('/', ' ')}"
        body = "\n".join(f"- {n}" for n in notes)
        if not verdict.ok:
            body = f"{body}\n\n{_format_gate_failure(verdict)}"
        git.run(root, "commit", "-m", f"{title}\n\n{body}")
        toolchain_after = _locked_workshop(self._root)
        if (
            toolchain_after != toolchain_before
            and toolchain_after
            and not os.environ.get(_REEXEC_FLAG)
        ):
            # The update just moved the running toolchain itself, and
            # the synced venv now holds newer code than this process.
            # The submit re-runs in a fresh interpreter so a fix the
            # update ships can protect its own submission; the resume
            # path submits the committed branch and redoes nothing.
            self._reexec()
        return Submission(title=title, body=body, gate_ok=verdict.ok)

    def _work(self) -> list[str]:
        from livery.workshop import (
            WORKSPACE_LOCKS,
            answer,
            probe_upgrade_exclude_newer_args,
        )

        notes: list[str] = []
        # A named workspace sibling resolves from source, so the lock
        # cannot move it: its movement is the floor, and only the
        # named floors move. External names go to the lock. Bare
        # moves everything in both homes.
        siblings = {p.name for p in discover_packages(self._root)}
        named_siblings = tuple(n for n in self._names if n in siblings)
        external = tuple(n for n in self._names if n not in siblings)
        ext_locks = (
            answer(self._root, WORKSPACE_LOCKS)
            if (self._root / "workshop.toml").is_file()
            else ()
        )
        self._allow_args = (
            probe_upgrade_exclude_newer_args(
                self._root, packages=external if self._names else ()
            )
            if (not self._names or external)
            else ()
        )
        if not self._names:
            run_uv("lock", "--upgrade", *self._allow_args, root=self._root)
            notes.append("lock: upgraded every dependency")
            for handler in ext_locks:
                notes += list(handler.update(self._root, ()))
            notes += bump_floors(self._root)
            return notes
        for name in external:
            run_uv(
                "lock", "--upgrade-package", name, *self._allow_args, root=self._root
            )
            notes.append(f"lock: upgraded {name}")
        if external:
            for handler in ext_locks:
                notes += list(handler.update(self._root, external))
        if named_siblings:
            notes += bump_floors(self._root, only=named_siblings)
        return notes

    def _reexec(self) -> None:
        """Finish in a fresh process running the just-synced toolchain."""
        print(
            "  the update moved livery-workshop itself; finishing in a"
            " fresh interpreter running the new code"
        )
        command = [
            "uv",
            "run",
            footman.prog(),
            "workflow.update",
        ]
        command += list(self._names)
        if self.armed:
            command.append("--armed")
        child_env = {**os.environ, _REEXEC_FLAG: "1"}
        if self._allow_red_pr:
            child_env[_ALLOW_RED_ENV] = "1"
        code = _spawn(command, self._root, child_env)
        raise SystemExit(code)

    def on_merged(self) -> None:
        """Merging is an update's completion; nothing follows."""


def _spawn(command: list[str], root: Path, env: dict[str, str]) -> int:
    """Run *command* in *root* with *env*; the exit code."""
    child = subprocess.run(command, cwd=root, env=env, check=False)
    return child.returncode


def _submission_from_head(root: Path, fallback_title: str) -> Submission:
    """Rebuild ``Submission`` (title, body, ``gate_ok``) from ``HEAD``'s commit."""
    message = git.commit_message(root, "HEAD")
    subject, sep, body = message.partition("\n\n")
    title = subject.strip() or fallback_title
    cleaned_body = body.strip() if sep else ""
    return Submission(
        title=title,
        body=cleaned_body,
        gate_ok=GATE_FAILED_TRAILER not in cleaned_body,
    )


def _format_gate_failure(verdict: GateResult) -> str:
    """Render a markdown failure summary and ``Gate-Status: failed`` trailer."""
    bullets = (
        "\n".join(f"- `{line}`" for line in verdict.summary)
        if verdict.summary
        else "- Gate exited without matching failure lines; see output below."
    )
    return (
        f"## Gate Failures (`fm check --fix` exited {verdict.code})\n\n"
        f"{bullets}\n\n"
        "<details><summary>Diagnostic output</summary>\n\n"
        f"```text\n{verdict.tail}\n```\n</details>\n\n"
        f"{GATE_FAILED_TRAILER}"
    )


def run_apply_project(root: Path) -> list[str]:
    """Compose workspace files in a fresh interpreter from the synced venv.

    ``run_uv("sync")`` just replaced the packages on disk, including
    ``livery-workshop`` and any extensions whose ``extension.toml`` may
    declare queries this older process does not know about. Importing
    ``livery.workshop._mount`` mounts every listed extension before
    refreshing ``toolroom.lock`` (when stale) and calling
    ``apply_project`` in a child interpreter, so the newly installed
    toolchain renders its own full file set without crashing on an
    out-of-date in-memory query registry.
    """
    with tempfile.TemporaryDirectory(prefix="livery-apply-") as tmp:
        out = Path(tmp) / "composed.json"
        result = tools.uv.opts(
            cwd=root,
            nofail=True,
            recorded=False,
        )("run", "--no-sync", "python", "-c", _APPLY_PROJECT_SCRIPT, str(out))
        if result.code != 0:
            fail(
                f"composing files from the updated toolchain failed (exit"
                f" {result.code}):\n{result.stdout[-6000:]}"
                f"{result.stderr[-3000:]}"
            )
        paths: list[str] = json.loads(out.read_text(encoding="utf-8"))
        return paths


def run_gate(root: Path, *, allow_red: bool = False) -> GateResult:
    """Run the gate with ``--fix`` over the update's changes.

    Strips ``WORKSHOP_TRIGGER`` so scheduled/maintenance runs prove the
    candidate branch like a normal pull request instead of failing on
    trigger-specific pytest marker filtering. When *allow_red* is False
    (interactive desk updates), a red gate stops leaving the changes
    uncommitted on the branch; when *allow_red* is True (unattended
    canary updates), returns a structured failing ``GateResult`` so the
    caller can commit and open an unarmed diagnostic PR.
    """
    gate_env = {k: v for k, v in os.environ.items() if k != TRIGGER_VARIABLE}
    gate_env["LIVERY_ALLOW_CI_FIX"] = "1"
    result = tools.uv.opts(
        cwd=root,
        env=gate_env,
        nofail=True,
        recorded=False,
    )("run", footman.prog(), "check", "--fix")
    if result.code == 0:
        return GateResult(ok=True, code=0)
    if not allow_red:
        fail(
            f"the gate is red on the update's changes (exit"
            f" {result.code}):\n{result.stdout[-6000:]}"
            f"{result.stderr[-3000:]}\n"
            "  The changes are uncommitted on this branch: fix the"
            " tree, then run the same update verb again to resume."
        )
    combined = f"{result.stdout}{result.stderr}"
    summary = tuple(
        line.strip()
        for line in combined.splitlines()
        if any(marker in line for marker in _GATE_FAIL_MARKERS)
    )[:25]
    return GateResult(
        ok=False,
        code=result.code,
        summary=summary,
        tail=combined[-6000:].strip(),
    )


def _live_releases(repo: Repository, root: Path) -> tuple[str, ...]:
    """The release workflows currently parking updates, by name."""
    return tuple(
        wf.name
        for wf in workflow_states(repo, root)
        if wf.kind is WorkflowKind.RELEASE and wf.state in PARKS_UPDATES
    )


def wait_for_releases(
    repo: Repository,
    root: Path,
    *,
    interactive: bool,
    timeout: float = BOUNDED_WAIT,
    poll: float = WAIT_POLL,
) -> bool:
    """Wait while releases fly; True when none remains in flight.

    The parked update's promise: it finishes itself once the last
    release completes. Interactive runs wait indefinitely, Ctrl-C
    always safe (re-entry resumes); non-interactive runs wait
    *timeout* then answer False, and the caller parks at exit 0.
    """
    from livery.workshop import (
        FollowTimedOut,
        ForgeUnreachable,
        Pending,
        follow,
    )

    announced = False

    def read() -> bool | Pending:
        nonlocal announced
        live = _live_releases(repo, root)
        if not live:
            return True
        if not announced:
            announced = True
            listed = ", ".join(live)
            print(
                f"  Release(s) in progress: {listed}. This update will be"
                " finished automatically once they all finish. Ctrl-C is"
                f" safe; run `{footman.prog()} workflow.update` any time to continue"
                " later."
            )
        return Pending()

    try:
        follow(
            repo,
            read,
            subject="the releases in flight",
            interval=poll,
            timeout=None if interactive else timeout,
            quiet=None,
        )
    except FollowTimedOut:
        return False
    except ForgeUnreachable as exc:
        fail(exc.line.strip())
    return True


def _drive(
    flavor: str,
    *,
    armed: bool,
    names: tuple[str, ...] = (),
) -> None:
    from livery.workshop import this_repository, workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    repo = this_repository(root)
    driver = UpdateDriver(root, flavor, armed=armed, names=names)
    run_workflow(driver, repo, root)
    if not armed:
        return
    # Parked by a live release: wait, then finish ourselves. The
    # re-run re-prepares (fresh floors included) and arms.
    if not _live_releases(repo, root):
        return
    interactive = footman.attended()
    # timeout and poll read at call time so a bounded test can move them.
    if wait_for_releases(
        repo, root, interactive=interactive, timeout=BOUNDED_WAIT, poll=WAIT_POLL
    ):
        fresh = UpdateDriver(root, flavor, armed=armed, names=names, refresh=True)
        run_workflow(fresh, repo, root)
        return
    print(
        "  still parked: the release outlasted the wait. Run"
        f" `{footman.prog()} workflow.update` any time to continue; the re-run also"
        " raises floors to whatever released meanwhile."
    )


@workflow.task(name="update")
def workflow_update(
    *names: str,
    armed: Annotated[bool, doc("arm the update's PR to merge on green")] = False,
) -> None:
    """Bring dependencies current in both of their homes.

    Bare upgrades every external dependency through the lock and
    raises every sibling floor to its latest release; naming
    dependencies scopes which move, never where, one workspace lock
    is one resolution. A named sibling moves its floor and only its
    floor, since the lock cannot move what resolves from source.
    """
    _drive("dependencies", armed=armed, names=names)


def _locked_workshop(root: pathlib.Path) -> str:
    """livery-workshop's locked registry version; empty when from source.

    The monorepo consumes the workshop from source, where the lock
    entry carries no registry version and the running code is always
    the tree's; only an instance's locked wheel can go stale under
    its own update.
    """
    lock = root / "uv.lock"
    if not lock.is_file():
        return ""
    text = lock.read_text("utf-8")
    marker = 'name = "livery-workshop"'
    start = text.find(marker)
    if start == -1:
        return ""
    block = text[start : start + 400]
    if "registry" not in block:
        return ""
    for line in block.splitlines():
        if line.startswith("version = "):
            return line.split('"')[1]
    return ""
