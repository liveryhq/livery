"""``fm status`` and the ``ci`` group.

``status`` says where the current branch's pull request stands and
exits that state's code (0 while nothing is wrong); ``--watch``
follows instead of reading once. The ``ci`` group acts on the head
commit's runs: ``ci.rerun`` re-runs the failed jobs, ``ci.cancel``
cancels what is still moving (the relief for a wedged queue),
``ci.status`` says where the head commit's runs stand and exits that
state's code, so a script can wait on main after a merge, and
``ci.logs`` prints the job logs, the one read that stays here so
logs reach an agent through the runner; both read the newest run of a
trigger instead under ``--trigger``, which is how the audit run's verdict
reaches a person. ``ci.dispatch`` starts a trigger that has a dispatch
entry (``pull-request``, ``audit``, ``maintenance``, ``release``, etc.)
and follows it to its verdict. ``ci.plan`` computes the dynamic check
matrix, per-leg tool subsets, and GitLab child pipeline. ``ci.reconcile``
recovers dropped crons, unstarted releases, and missed path-filtered
workflows. ``ci.run`` runs one job of a trigger
(livery.workshop._triggers), the one verb the emitted shells call;
``ci.verdict`` is the gate job's judgement of the jobs it needs.
``ci.timings`` prints the timing rows the gate writes on
that store (livery.workshop._metrics), ``ci.balance`` reads the
same rows to predict each platform's wall at one to several shards
and propose the counts (livery.workshop._balance), and
``ci.usage`` sums the same rows into runner-minutes per runner
label, priced where GitHub would bill them
(livery.workshop._usage), ``ci.flaky`` lists flaky tests still
active on the current checkout from the proved record
(livery.workshop._proved), and ``ci.narrowing`` reports per-item
blast-radius, undeclared cross-package coupling, and branch diff
selection from the proved record (livery.workshop._narrowing_report);
the hidden
``ci.metrics.collect`` is the gate job's writer ``ci.run`` schedules,
the hidden ``ci.fold`` folds each platform's shards into one leg
before the judges read, and the hidden ``ci.leg`` is each check leg's
one write of its row.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import livery.footman as footman
from livery import git
from livery.footman import Failed, doc, fail, group, pre_tasks, suggest
from livery.forge import (
    Annotation,
    ForgeError,
    Job,
    PullRequest,
    Repository,
    Run,
    Unsupported,
)
from livery.workshop._ci_context import state_store
from livery.workshop._extensions import workspace_root
from livery.workshop._triggers import TRACE
from livery.workshop._verdict import (
    EXIT_CI_FAILED,
    EXIT_PENDING,
    EXIT_TIMEOUT,
    EXIT_UNREACHABLE,
    FollowTimedOut,
    ForgeUnreachable,
    JobWatch,
    Pending,
    follow,
)

PullRef = Annotated[
    str,
    doc("pull request number (optional leading #); the current branch's PR when empty"),
]

ci = group("ci", help="The head commit's CI runs")


@pre_tasks
def remember_mounted_tasks(inv: footman.Invocation) -> None:
    """Keep this run's merged task tree for the declared triggers' task check.

    A ``[[ci.trigger]]`` names a task some extension mounts; the check reads
    the tree discovery merged for this invocation, which the
    module-level registry no longer holds by the time a task runs.
    """
    from livery.workshop import _triggers

    _triggers.MOUNTED = inv.tasks


def _resolved() -> tuple[Repository, Path]:
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    from livery.workshop._forge_lane import this_repository

    return this_repository(root), root


def _try_resolved(subject: str) -> tuple[Repository, Path] | None:
    """Resolve ``(repo, root)`` for fail-open metrics tasks, printing on refusal."""
    try:
        return _resolved()
    except (ForgeError, Failed) as error:
        print(f"  {subject}: skipped ({error})")
        return None


def _resolved_admin() -> tuple[Repository, Path]:
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    from livery.workshop._forge_lane import admin_repository

    repo, _var = admin_repository(root)
    return repo, root


def _target_pr(
    repo: Repository, root: Path, ref: str, *, allow_closed: bool = False
) -> PullRequest | None:
    """Resolve an explicit pull request number, or None when absent."""
    del root
    if not ref:
        return None
    cleaned = ref.strip().lstrip("#")
    if not cleaned.isdigit() or int(cleaned) <= 0:
        fail(f"{ref!r} is not a pull request number: pass digits (e.g. 42 or #42)")
    number = int(cleaned)
    found = repo.pr.get(number)
    if found is None:
        fail(f"PR #{number} does not exist in this repository")
    if not allow_closed and found.state != "open":
        fail(f"PR #{number} is {found.state}")
    return found


def _head_sha(repo: Repository, root: Path) -> str:
    """The commit whose runs matter: the PR's head, else the local HEAD.

    After a push the two agree; the pull request's answer also covers
    a checkout that has moved on locally since the push.
    """
    pr = repo.pr.find_by_head(git.current_branch(root))
    return pr.head_sha if pr is not None else git.head_sha(root)


#: How many times `rerun_flow` reads a rerun back, and the pause between
#: reads, while an asynchronous forge (GitHub Actions) transitions the
#: run from ``completed`` to ``queued``.
_RERUN_POLLS = 6
_RERUN_POLL_INTERVAL = 1.5


def _confirm_rerun(
    repo: Repository,
    run: Run,
    *,
    polls: int = _RERUN_POLLS,
    interval: float = _RERUN_POLL_INTERVAL,
) -> Run | None:
    """Read *run* back until it leaves ``completed`` or *polls* reads expire."""
    after: Run | None = None
    for attempt in range(max(1, polls)):
        if attempt > 0 and interval > 0:
            time.sleep(interval)
        after = next(
            (
                candidate
                for candidate in repo.checks.runs(head_sha=run.head_sha)
                if candidate.id == run.id
            ),
            None,
        )
        if after is None or after.status != "completed":
            return after
    return after


def _workflow_exists_at_head(root: Path, workflow: str) -> bool:
    """Whether *workflow* still exists in the checkout at *root*."""
    if not workflow:
        return True
    if "/" in workflow:
        return (root / workflow).is_file()
    if workflow.endswith((".yml", ".yaml")):
        dirs = [
            root / rel
            for rel in (".github/workflows", ".gitea/workflows")
            if (root / rel).is_dir()
        ]
        if dirs:
            return any((directory / workflow).is_file() for directory in dirs)
    return True


def _reprove_main_after_degrade(
    repo: Repository,
    root: Path,
    *,
    default_branch: str = "main",
) -> str:
    """Best-effort re-run/dispatch of ``main`` CI once runner degradation ends."""
    from livery.workshop._triggers import workflow_of

    ci_wf = workflow_of("pull-request")
    try:
        head_sha = git.head_sha(root)
    except git.GitError:
        head_sha = ""
    try:
        runs = tuple(repo.checks.runs(workflow=ci_wf, limit=15))
    except (ForgeError, Unsupported, OSError):
        return ""
    main_runs = [
        r
        for r in runs
        if (not r.ref or _short_ref(r.ref) == default_branch)
        and r.event in ("push", "workflow_dispatch")
        and (not head_sha or r.head_sha == head_sha)
    ]
    if any(r.status != "completed" for r in main_runs):
        return ""
    latest = main_runs[0] if main_runs else None
    if latest is not None:
        try:
            repo.checks.rerun(latest.id, failed_only=False)
            return (
                f"re-running {ci_wf} (run {latest.id}) on {default_branch} to re-prove"
            )
        except (ForgeError, Unsupported, OSError):
            pass
    try:
        repo.checks.dispatch(ci_wf, ref=default_branch)
        return f"dispatched {ci_wf} on {default_branch} to re-prove"
    except (ForgeError, Unsupported, OSError):
        return ""


def _effective_run_workflow(run: Run, check_workflow: str) -> str:
    """Return *run*'s workflow, defaulting unnamed push/PR runs to *check_workflow*."""
    if run.workflow:
        return run.workflow
    if run.event in ("push", "pull_request", "merge_request_event"):
        return check_workflow
    return ""


def _latest_runs_by_workflow(
    runs: tuple[Run, ...], check_workflow: str
) -> tuple[Run, ...]:
    """Keep the deciding run per effective workflow, dropping child pipelines."""
    filtered = tuple(r for r in runs if r.event != "parent_pipeline")
    effective_runs = filtered if filtered else runs
    decided: set[str] = set()
    skipped_by_wf: dict[str, Run] = {}
    kept: list[Run] = []
    for run in effective_runs:
        wf = _effective_run_workflow(run, check_workflow)
        if not wf:
            kept.append(run)
            continue
        if wf in decided:
            continue
        if run.status == "completed" and run.conclusion == "skipped":
            skipped_by_wf.setdefault(wf, run)
            continue
        decided.add(wf)
        skipped_by_wf.pop(wf, None)
        kept.append(run)
    kept.extend(skipped_by_wf.values())
    return tuple(kept)


def rerun_flow(
    repo: Repository,
    root: Path,
    *,
    failed_only: bool = True,
    settle_interval: float = _RERUN_POLL_INTERVAL,
    pr: PullRequest | None = None,
) -> None:
    """Re-run the failed runs that hold this branch's (or *pr*'s) verdict.

    The verdict is each workflow's newest run on a commit this branch
    contains (or on *pr*'s head commit when *pr* is given). The head
    commit's runs are the common case, but a workflow triggered on an
    earlier commit (a merged release squash, a path-filtered job) keeps
    its verdict until it re-runs, so scoping to the head sha alone
    would miss it. With *failed_only* the failed jobs alone rerun,
    including failed shards of a sharded check leg: passing shards keep
    their refs and rerun shards align their scope with passing siblings
    under the checkout's own durations bound. Only when the verdict job
    failed alone (after collect already consumed the legs' rows) does
    the whole run rerun. Each rerun is read back: a forge that quietly
    ignores the request is named, never reported as re-running. Off
    main, a run on a commit main already contains is main's verdict (a
    scheduled run, a merge-trigger run): it is named and left for a
    re-run from main.
    """
    from livery.workshop._triggers import BUILTIN, workflow_of

    release_workflow = workflow_of("release")
    check_workflow = workflow_of("pull-request")
    if pr is not None:
        sha = pr.head_sha
        on_main = False
        newest: dict[str, Run] = {}
        for run in repo.checks.runs(head_sha=sha):
            if run.event == "parent_pipeline":
                continue
            wf = _effective_run_workflow(run, check_workflow)
            if wf not in newest:
                newest[wf] = run
        scope_label = f"PR #{pr.number}"
    else:
        sha = _head_sha(repo, root)
        on_main = git.current_branch(root) == "main"
        newest = {}
        # The newest hundred, asked of the forge so a repository with a
        # long run history stays cheap. A run on a sha this clone does not
        # contain belongs to another branch and is skipped. Workflows deleted
        # at HEAD are never resurrected, and on main the check workflow
        # matches HEAD alone while path-filtered and release workflows keep
        # their newest ancestor verdict.
        for run in repo.checks.runs(limit=100):
            if run.event == "parent_pipeline":
                continue
            wf = _effective_run_workflow(run, check_workflow)
            if wf in newest:
                continue
            if not _workflow_exists_at_head(root, wf):
                continue
            wf_name = wf.rsplit("/", 1)[-1]
            if on_main and wf_name == check_workflow and run.head_sha != sha:
                continue
            if run.head_sha == sha or git.is_ancestor(root, run.head_sha, "HEAD"):
                newest[wf] = run
        scope_label = "this branch"
    failed = [
        run
        for run in newest.values()
        if run.status == "completed" and run.conclusion != "success"
    ]
    mains = [
        run
        for run in failed
        if not on_main
        and run.head_sha != sha
        and git.is_ancestor(root, run.head_sha, "origin/main")
        and _effective_run_workflow(run, check_workflow).rsplit("/", 1)[-1]
        != release_workflow
    ]
    for run in mains:
        label = _effective_run_workflow(run, check_workflow)
        print(
            f"  {label} (run {run.id}) failed on {run.head_sha[:10]}, which"
            " main already has: it is main's verdict, so re-run it from main"
        )
    failed = [run for run in failed if run not in mains]
    if not failed and mains:
        return
    if not failed:
        running = [run for run in newest.values() if run.status != "completed"]
        for run in running:
            red = [
                job.name
                for job in repo.checks.jobs(run.id)
                if job.status == "completed" and job.conclusion not in _GREEN
            ]
            so_far = f" ({', '.join(red)} red so far)" if red else ""
            label = _effective_run_workflow(run, check_workflow)
            print(
                f"  {label} (run {run.id}) is still in progress{so_far}: a"
                f" re-run needs its verdict first, `{footman.prog()} ci.status --wait`"
            )
        if not running:
            print(f"  nothing failed on {scope_label} as of {sha[:10]}")
        return
    verdict_jobs = {entry.job for entry in BUILTIN if entry.task == "ci.verdict"}
    for run in failed:
        workflow = _effective_run_workflow(run, check_workflow).rsplit("/", 1)[-1]
        # A release wave is the train's: its recovery re-dispatches
        # at the squash with the right driver, which a rerun of the
        # same run cannot do. On main it is this branch's verdict.
        if workflow == release_workflow and not on_main:
            print(
                f"  {workflow} (run {run.id}) is a release wave, left to the"
                f" train: `{footman.prog()} workflow.release <set>` re-dispatches it"
            )
            continue
        whole = not failed_only
        if failed_only:
            # The verdict job judges the legs' rows, which the first
            # attempt's collect dropped; re-run alone it can only fail.
            red = [
                job.name
                for job in repo.checks.jobs(run.id)
                if job.status == "completed" and job.conclusion not in _GREEN
            ]
            if red and all(job in verdict_jobs for job in red):
                whole = True
                print(
                    f"  {workflow} (run {run.id}): only the verdict job failed,"
                    " and it judges the legs' rows; the whole run is asked to run again"
                )
        repo.checks.rerun(run.id, failed_only=not whole)
        after = _confirm_rerun(repo, run, interval=settle_interval)
        if after is not None and after.status == "completed":
            print(
                f"  {run.workflow} (run {run.id}): the forge did not"
                f" restart it; still {after.conclusion}"
            )
        else:
            print(f"  re-running {run.workflow} (run {run.id})")


@ci.task(name="rerun")
def ci_rerun(
    pr: PullRef = "",
    failed_only: Annotated[bool, doc("re-run only the failed jobs")] = True,
) -> None:
    """Re-run the head commit's (or a numbered PR's) failed runs.

    The failed jobs alone by default (including failed shards of a
    sharded check leg); the whole run under ``--no-failed-only`` or
    when only the verdict job failed.
    """
    repo, root = _resolved()
    target = _target_pr(repo, root, pr)
    rerun_flow(repo, root, failed_only=failed_only, pr=target)


def cancel_flow(
    repo: Repository,
    root: Path,
    *,
    force: bool = False,
    pr: PullRequest | None = None,
) -> None:
    """Cancel the head commit's (or *pr*'s) unfinished runs.

    The relief for a wedged queue; ``force`` reaches the runs a plain
    cancel cannot, where the forge grants the capability.
    """
    sha = pr.head_sha if pr is not None else _head_sha(repo, root)
    label = f"PR #{pr.number} ({sha[:10]})" if pr is not None else sha[:10]
    cancelled = 0
    for run in repo.checks.runs(head_sha=sha):
        if run.status != "completed":
            repo.checks.cancel_run(run.id, force=force)
            print(f"  cancelled {run.workflow} (run {run.id})")
            cancelled += 1
    if not cancelled:
        print(f"  nothing running for {label}")


@ci.task(name="cancel")
def ci_cancel(
    pr: PullRef = "",
    force: Annotated[bool, doc("force-cancel a wedged run")] = False,
) -> None:
    """Cancel the head commit's (or a numbered PR's) unfinished runs."""
    repo, root = _resolved()
    target = _target_pr(repo, root, pr)
    cancel_flow(repo, root, force=force, pr=target)


#: The run conclusions that are not red.
_GREEN = ("success", "skipped", "neutral")


def cancel_superseded_runs(repo: Repository, sha: str) -> list[str]:
    """Cancel the runs still moving for *sha*, a commit a newer push has superseded.

    A push that moves a branch's head leaves the old head's runs
    running with nothing left to read them, and on a shared runner
    they delay the new head's. The cancel is best effort: a run the
    forge refuses to cancel (already terminal, cancelling) is named
    and left. Returns one line per run touched.
    """
    lines: list[str] = []
    try:
        runs = repo.checks.runs(head_sha=sha)
    except ForgeError as error:
        return [f"  superseded runs for {sha[:12]}: not read ({error})"]
    for run in runs:
        if run.status == "completed":
            continue
        try:
            repo.checks.cancel_run(run.id)
        except ForgeError as error:
            lines.append(
                f"  superseded run {run.id} for {sha[:12]}: not cancelled ({error})"
            )
            continue
        lines.append(f"  superseded run {run.id} for {sha[:12]}: cancelled")
    return lines


#: How many of a workflow's newest runs a follow or a dispatch reads. A
#: run that started since the last read is among them, however long the
#: history behind them is.
RECENT_RUNS = 20


def trigger_runs(
    repo: Repository,
    trigger: str,
    root: Path | None = None,
    *,
    limit: int = RECENT_RUNS,
) -> tuple[Run, ...]:
    """The newest *limit* runs of *trigger*'s workflow, whatever commit they checked.

    Newest first. Asked of the workflow's own listing for each of the
    trigger's events, so a forge with a long history answers with one
    page. The workflow's file name is compared here as well (GitHub
    lists the path, Gitea the file; the basename is the comparison). A
    forge that names no workflow on a run (GitLab) answers by event
    alone.
    """
    from livery.workshop._triggers import events_of, workflow_of

    root = root if root is not None else workspace_root()
    workflow = workflow_of(trigger, root)
    found: dict[int, Run] = {}
    for event in events_of(root, trigger):
        for run in repo.checks.runs(event=event, workflow=workflow, limit=limit):
            if not run.workflow or run.workflow.rsplit("/", 1)[-1] == workflow:
                found[run.id] = run
    newest = sorted(found.values(), key=lambda run: run.id, reverse=True)
    return tuple(newest[:limit] if limit else newest)


def _run_line(run: Run) -> str:
    """One run: workflow, conclusion or status, event, commit, page."""
    return (
        f"  {run.workflow:14} {run.conclusion or run.status:12}"
        f" {run.event:17} {run.head_sha[:10]} {run.url}"
    )


def follow_run(
    repo: Repository,
    trigger: str,
    run: Run,
    *,
    interval: float = 15,
    timeout: float = 1800,
) -> int:
    """Follow *run* of *trigger* to its verdict; return that state's exit.

    Progress prints on state changes and every minute. Green is 0;
    red is 13 with the red jobs named; a wait that runs out is 14; a
    forge unreachable past the transient budget is 15.
    """

    def read() -> Run | Pending:
        current = next((r for r in trigger_runs(repo, trigger) if r.id == run.id), run)
        if current.status == "completed":
            return current
        return Pending(
            f"  waiting: {trigger} run {current.id} is {current.status}",
            key=current.status,
        )

    try:
        current = follow(
            repo,
            read,
            subject=f"{trigger} run {run.id} {run.url}",
            interval=interval,
            timeout=timeout,
        )
    except ForgeUnreachable as exc:
        print(exc.line)
        return EXIT_UNREACHABLE
    except FollowTimedOut as exc:
        print(f"  still {exc.last.state} after {timeout:.0f}s; {run.url}")
        return EXIT_TIMEOUT
    word, code = runs_state((current,))
    print(f"  {word}: {trigger} run {current.id} {current.conclusion} {current.url}")
    if code:
        for job in repo.checks.jobs(current.id):
            if job.conclusion not in _GREEN:
                print(f"    {job.name}: {job.conclusion or job.status}")
    return code


def _short_ref(ref: str) -> str:
    """*ref* as a forge names a run's ref: ``refs/heads/main`` is ``main``."""
    for prefix in ("refs/heads/", "refs/tags/"):
        if ref.startswith(prefix):
            return ref[len(prefix) :]
    return ref


def remote_head(root: Path, ref: str) -> str:
    """The commit branch *ref* names on origin; empty for a tag or a missing branch.

    The commit a dispatched run checks out, read just before the
    dispatch. A tag names one commit for good, so only a branch is
    read. An unreachable origin refuses, naming git's words.
    """
    name = ref if ref.startswith("refs/") else f"refs/heads/{ref}"
    if not name.startswith("refs/heads/"):
        return ""
    try:
        return git.ls_remote(root, name).get(name, "")
    except git.GitError as error:
        fail(
            f"cannot read {ref} on origin, the commit that tells the dispatched"
            f" run from another: {error}"
        )


def _named(run: Run) -> str:
    """One run as a refusal names it: id, ref, commit, page."""
    return f"run {run.id} on {run.ref or '?'} at {run.head_sha[:10]} {run.url}"


def own_runs(
    runs: tuple[Run, ...],
    *,
    seen: set[int],
    started: int | None,
    ref: str,
    head: str,
) -> list[Run]:
    """The runs among *runs* that may be the one a dispatch on *ref* started.

    *started* is the id the forge's answer named, and settles it.
    Without one, a run qualifies when it is a dispatched run, is not
    in *seen* (the listing read just before the dispatch), checked
    out *ref*, and, when *head* names a commit, checked out that
    commit. A run of another ref never qualifies, however new.
    """
    if started is not None:
        return [run for run in runs if run.id == started]
    return [
        run
        for run in runs
        if run.id not in seen
        and run.event == "workflow_dispatch"
        and _short_ref(run.ref) == _short_ref(ref)
        and (not head or run.head_sha == head)
    ]


def dispatch_flow(
    repo: Repository,
    *,
    trigger: str,
    ref: str,
    head: str = "",
    follow: bool = True,
    interval: float = 15,
    timeout: float = 1800,
    register_timeout: float = 60,
    only: str = "",
    given: tuple[str, ...] = (),
) -> int:
    """Start *trigger* on *ref* by hand; follow it to its verdict; return the exit.

    Refuses a trigger without a dispatch entry, naming what starts it
    instead. *only* names the scheduled tasks the run takes,
    comma-separated, for a trigger that takes the input: a rehearsal
    names the loop alone. A name the trigger does not run, or *only* on
    a trigger without the input, refuses before anything is dispatched.
    *given* has the trigger's other inputs, ``name=value`` each. One it
    does not take refuses, and so does a required one that is missing.

    The dispatch is confirmed by its own run: the one the forge's
    answer names, or else the one dispatched run of *ref* that was
    not listed before the dispatch and, when *head* is given, checked
    out that commit, the one *ref* named just before. A run of another
    ref is never followed. Two or more such runs refuse, naming each,
    since the listing cannot tell which one this dispatch started.
    None within *register_timeout* is reported with the verb that
    reads the trigger later and the dispatched runs of other refs or
    commits that did appear, exit 14. Without *follow* the run is
    named and the exit is 18 while it moves.
    """
    from livery.workshop._triggers import (
        ONLY,
        asked_tasks,
        dispatchable,
        trigger_by_name,
        workflow_of,
    )

    root = workspace_root()
    names = trigger_by_name(root)
    if trigger not in names:
        fail(f"{trigger!r} is not a trigger; the triggers are {', '.join(names)}")
    starts = dispatchable(root)
    if trigger not in starts:
        if names[trigger].ref_input:
            fail(
                f"the {trigger} trigger requires a ref input; start it with"
                f" `{footman_prog()} workflow.{trigger}.dispatch` instead of"
                f" `{footman_prog()} ci.dispatch`"
            )
        fail(
            f"the {trigger} trigger has no dispatch entry: it runs on a push to"
            f" main; `{footman_prog()} ci.dispatch` starts"
            f" {', '.join(starts)}"
        )
    inputs: dict[str, str] = {}
    if only:
        if ONLY not in {item.name for item in names[trigger].inputs}:
            takes = [
                name
                for name, found in names.items()
                if ONLY in {i.name for i in found.inputs}
            ]
            fail(
                f"the {trigger} trigger takes no --only;"
                f" {', '.join(takes) or 'no trigger'} does"
            )
        if root is None:
            fail("--only reads the workspace's schedule: run it inside a workspace")
        asked = asked_tasks(root, trigger, only)
        inputs[ONLY] = ",".join(asked)
    takes_inputs = {item.name: item for item in names[trigger].inputs}
    for pair in given:
        name, equals, value = pair.partition("=")
        if not equals or name not in takes_inputs or name == ONLY:
            takes_these = ", ".join(key for key in takes_inputs if key != ONLY)
            fail(
                f"--inputs takes name=value, not {pair!r}: the {trigger} trigger has"
                f" {takes_these or 'no inputs'}"
            )
        inputs[name] = value
    absent = [
        item.name
        for item in takes_inputs.values()
        if item.required and not inputs.get(item.name)
    ]
    if absent:
        fail(f"the {trigger} trigger needs --inputs={'=...,'.join(absent)}=...")
    workflow = workflow_of(trigger, root)
    seen = {run.id for run in trigger_runs(repo, trigger)}
    try:
        started = repo.checks.dispatch(workflow, ref=ref, inputs=inputs or None)
    except Unsupported as exc:
        fail(f"this forge cannot dispatch a workflow: {exc}")
    except ForgeError as exc:
        fail(f"the forge refused the {trigger} dispatch on {ref}: {exc}")
    running = f", running {inputs[ONLY]} alone" if inputs.get(ONLY) else ""
    at = f" at {head[:10]}" if head else ""
    print(f"  dispatched the {trigger} trigger on {ref}{at} ({workflow}){running}")
    last_runs: tuple[Run, ...] = ()

    def registered() -> Run | Pending:
        nonlocal last_runs
        last_runs = trigger_runs(repo, trigger)
        own = own_runs(last_runs, seen=seen, started=started, ref=ref, head=head)
        if len(own) > 1:
            fail(
                f"{len(own)} {trigger} runs started on {ref}{at} after this"
                " dispatch, and the forge's answer named none of them, so it"
                f" cannot tell which one is its own: {'; '.join(map(_named, own))}."
                " Read them on the forge, or dispatch again once no other"
                f" {trigger} dispatch on {ref} is starting"
            )
        return own[0] if own else Pending()

    # `follow` is this verb's flag; the helper comes in under its own name.
    from livery.workshop._verdict import follow as follow_until

    try:
        run = follow_until(
            repo,
            registered,
            subject=f"the {trigger} run of {ref}{at}",
            interval=interval,
            timeout=register_timeout,
            quiet=None,
        )
    except ForgeUnreachable as exc:
        fail(exc.line.strip())
    except FollowTimedOut:
        print(
            f"  the dispatch was accepted but no {trigger} run of {ref}{at}"
            f" appeared within {register_timeout:.0f}s; `{footman_prog()}"
            f" ci.status --trigger={trigger}` reads one that appears later"
        )
        others = [
            run
            for run in last_runs
            if run.id not in seen and run.event == "workflow_dispatch"
        ]
        if others:
            print(f"  not its own: {'; '.join(map(_named, others))}")
        return EXIT_TIMEOUT
    print(f"  {trigger}: run {run.id} {run.url}")
    if not follow:
        return runs_state((run,))[1]
    return follow_run(repo, trigger, run, interval=interval, timeout=timeout)


def footman_prog() -> str:
    """The runner's name, for a remedy in a message."""
    import livery.footman as footman

    return footman.prog()


def _dispatchable_triggers() -> list[str]:
    """Triggers ``fm ci.dispatch`` can start, for shell completion."""
    from livery.workshop._triggers import dispatchable

    return list(dispatchable(workspace_root()))


def _all_triggers() -> list[str]:
    """Every declared trigger in the workspace, for shell completion."""
    from livery.workshop._triggers import trigger_by_name

    return list(trigger_by_name(workspace_root()))


@ci.task(name="dispatch")
def ci_dispatch(
    trigger: Annotated[
        str,
        doc("the trigger to start: builtin, extension-contributed, or package-defined"),
        suggest(_dispatchable_triggers, strict=False),
    ] = "audit",
    ref: Annotated[str, doc("the branch or tag the run checks out")] = "main",
    follow: Annotated[bool, doc("wait for the run's verdict")] = True,
    interval: Annotated[int, doc("poll seconds")] = 15,
    timeout: Annotated[int, doc("deadline seconds for the verdict")] = 1800,
    only: Annotated[
        str,
        doc(
            "comma-separated tasks to run alone when the trigger supports"
            " --only; empty runs everything"
        ),
    ] = "",
    inputs: Annotated[
        str, doc("the trigger's own inputs, name=value, comma-separated")
    ] = "",
) -> None:
    """Start a trigger on the forge by hand and follow it to its verdict.

    ``pull-request``, ``audit``, ``maintenance``, ``release``, and
    standalone workflows carry a dispatch entry. A dispatched
    pull-request run pays the full gate on *ref*, since the check verb
    narrows on a pull request alone, and its stamp writes a full row for
    the tree it proved; an audit run runs the full unnarrowed cross-platform
    and cross-Python suite on demand.
    The run followed is the dispatch's own: the one the forge names,
    or the one dispatched run of *ref*, at the commit origin names for
    it, that appeared after the dispatch. Two such runs refuse, naming
    both. Exits green 0, red 13 with the red jobs named, a run that
    never registered or a wait that runs out 14, a forge unreachable
    for five polls in a row 15, and, with ``--no-follow``, 18 while
    the run moves.
    """
    repo, root = _resolved()
    code = dispatch_flow(
        repo,
        trigger=trigger,
        ref=ref,
        head=remote_head(root, ref),
        follow=follow,
        interval=interval,
        timeout=timeout,
        only=only,
        given=tuple(pair for pair in inputs.split(",") if pair),
    )
    if code:
        raise SystemExit(code)


def runs_state(runs: tuple[Run, ...]) -> tuple[str, int]:
    """The one word for *runs* together and its exit: green 0, pending 18, red 13.

    No run at all is pending: the forge may not have registered the
    push yet, and a script waiting on it keeps waiting. A run still
    moving is pending whatever the others concluded. Red is any run
    that completed with a conclusion that is not green.
    """
    if not runs or any(run.status != "completed" for run in runs):
        return "pending", EXIT_PENDING
    if any(run.conclusion not in _GREEN for run in runs):
        return "red", EXIT_CI_FAILED
    return "green", 0


def runs_status_flow(
    repo: Repository,
    root: Path,
    *,
    wait: bool = False,
    interval: float = 15,
    timeout: float = 1800,
    trigger: str = "",
    pr: PullRequest | None = None,
) -> int:
    """Print the head commit's (or *pr*'s) runs and their state; return its exit.

    One line per run, workflow, status or conclusion, event, commit,
    and page, then the word for all of them. With *trigger* the one run
    read is the newest of that trigger's workflow, whatever commit it
    checked: the scheduled's verdict, which no commit of a branch
    carries. With *wait* the read repeats every *interval* seconds
    while the state is pending, until *timeout*, which exits 14; a
    transport error under *wait* is a retry, and a run of them that
    reaches the budget exits 15. Without *wait* an unreadable forge
    is named in one line and exits 15 at once.
    """
    if pr is not None and trigger:
        fail("name a pull request or --trigger, not both")
    sha = ""
    if trigger:
        subject = f"the {trigger} trigger"
        nothing = f"no {trigger} runs yet"
    elif pr is not None:
        sha = pr.head_sha
        subject = f"PR #{pr.number} ({sha[:10]})"
        nothing = f"no runs yet for {subject}"
    else:
        sha = _head_sha(repo, root)
        subject = sha[:10]
        nothing = f"no runs yet for {sha[:10]}"
    seen_runs: dict[int, str] = {}
    jobs = JobWatch()

    def read() -> tuple[str, int, int]:
        from livery.workshop._triggers import workflow_of

        check_workflow = workflow_of("pull-request")
        if trigger:
            runs = trigger_runs(repo, trigger, limit=1)
        else:
            raw_runs = repo.checks.runs(head_sha=sha)
            non_child = tuple(r for r in raw_runs if r.event != "parent_pipeline")
            runs = non_child if non_child else raw_runs
        # A line per run when it moves, and a line per job likewise;
        # a poll that changes nothing prints nothing.
        for run in runs:
            if seen_runs.get(run.id) != (run.conclusion or run.status):
                seen_runs[run.id] = run.conclusion or run.status
                print(jobs.stamp() + _run_line(run).lstrip())
        if not trigger:
            jobs.report(repo, sha)
        judged = runs if trigger else _latest_runs_by_workflow(runs, check_workflow)
        word, code = runs_state(judged)
        if not runs:
            print(f"  {nothing}")
        return word, code, len(runs)

    def settled() -> tuple[str, int, int] | Pending:
        answer = read()
        return Pending() if answer[1] == EXIT_PENDING else answer

    if wait:
        try:
            word, code, count = follow(
                repo,
                settled,
                subject=f"the runs for {subject}",
                interval=interval,
                timeout=timeout,
                quiet=None,
            )
        except ForgeUnreachable as exc:
            print(exc.line)
            return EXIT_UNREACHABLE
        except FollowTimedOut:
            print(f"  still pending after {timeout:.0f}s")
            return EXIT_TIMEOUT
    else:
        # One read, no retry: an unreadable forge is named in one line
        # with the retrying form, never a traceback.
        try:
            word, code, count = read()
        except ForgeError as exc:
            print(
                f"  the forge answered {exc} while reading the runs for {subject};"
                f" run again, or `{footman_prog()} ci.status --wait` to retry"
            )
            return EXIT_UNREACHABLE
    print(f"  {word}: {count} run(s) for {subject}")
    return code


def _runs_entry_line(
    run: Run,
    *,
    workflow_width: int = 14,
    state_width: int = 12,
    event_width: int = 17,
    ref_width: int = 24,
) -> str:
    """One repository-wide run line: id, workflow, state, event, ref, commit, time."""
    workflow = run.workflow or "-"
    state = run.conclusion or run.status
    ref = run.ref or "-"
    parts = [
        f"  #{run.id}",
        f"{workflow:{workflow_width}}",
        f"{state:{state_width}}",
        f"{run.event:{event_width}}",
        f"{ref:{ref_width}}",
        run.head_sha[:10],
    ]
    if run.created_at:
        parts.append(run.created_at)
    if run.url:
        parts.append(run.url)
    return " ".join(parts)


def list_runs_flow(
    repo: Repository,
    *,
    limit: int = 10,
    active: bool = False,
    ref: str = "",
    workflow: str = "",
    event: str = "",
) -> int:
    """Print recent or active CI runs across the repository, newest first.

    Refuses a non-positive *limit*. Reads the forge's repository-wide
    run listing with *workflow* and *event* pushed down to the forge;
    *active* (runs whose status is not ``completed``) and *ref* filter
    over a wider window so *limit* matching runs still surface. Exits
    0 when read cleanly, or 15 when the forge cannot be read.
    """
    if limit < 1:
        fail("limit must be at least 1")
    window = max(limit * 5, 50) if (active or ref) else limit
    try:
        fetched = repo.checks.runs(event=event, workflow=workflow, limit=window)
    except ForgeError as exc:
        print(
            f"  the forge answered {exc} while reading the repository's runs; run again"
        )
        return EXIT_UNREACHABLE
    matched = [
        run
        for run in fetched
        if (not active or run.status != "completed") and (not ref or run.ref == ref)
    ][:limit]
    if not matched:
        qualifiers = [
            f"{name}={value}"
            for name, value in (("ref", ref), ("workflow", workflow), ("event", event))
            if value
        ]
        suffix = f" ({', '.join(qualifiers)})" if qualifiers else ""
        kind = "active " if active else ""
        print(f"  no {kind}runs{suffix}")
        return 0
    workflow_width = max(len(run.workflow or "-") for run in matched)
    state_width = max(len(run.conclusion or run.status) for run in matched)
    event_width = max(len(run.event) for run in matched)
    ref_width = max(len(run.ref or "-") for run in matched)
    for run in matched:
        print(
            _runs_entry_line(
                run,
                workflow_width=workflow_width,
                state_width=state_width,
                event_width=event_width,
                ref_width=ref_width,
            )
        )
    return 0


@ci.task(name="runs", effect="query")
def ci_runs(
    limit: Annotated[int, doc("maximum number of runs to show")] = 10,
    active: Annotated[bool, doc("only queued or in-progress runs")] = False,
    ref: Annotated[str, doc("filter to runs on this branch or tag")] = "",
    workflow: Annotated[str, doc("filter to this workflow file")] = "",
    event: Annotated[str, doc("filter to this trigger event")] = "",
) -> None:
    """List recent or active CI runs across the repository.

    Reads the forge's repository-wide run listing across every branch
    and workflow, newest first, so runner contention (an active push
    on main, another pull request's shards) is visible without leaving
    ``fm``. ``--active`` keeps only queued and in-progress runs;
    ``--ref``, ``--workflow`` and ``--event`` narrow the listing.
    """
    repo, _root = _resolved()
    code = list_runs_flow(
        repo,
        limit=limit,
        active=active,
        ref=ref,
        workflow=workflow,
        event=event,
    )
    if code:
        raise SystemExit(code)


@ci.task(name="status", effect="query")
def ci_status(
    pr: PullRef = "",
    wait: Annotated[bool, doc("poll until the runs are no longer pending")] = False,
    interval: Annotated[int, doc("poll seconds under --wait")] = 15,
    timeout: Annotated[int, doc("deadline seconds under --wait")] = 1800,
    trigger: Annotated[
        str,
        doc("read the newest run of this trigger instead"),
        suggest(_all_triggers, strict=False),
    ] = "",
) -> None:
    """Say where the head commit's (or a numbered PR's) runs stand; exit its code.

    Green exits 0, red 13, pending 18, a wait that runs out 14, and
    a forge unreachable for five polls in a row under the wait 15,
    so a script can ask whether main's push has finished after a
    merge. The head is the pull request's when one is named or the
    branch has one, else the local HEAD, so on main after a pull it
    is the merge. ``--trigger=audit`` reads the newest audit run
    instead, by workflow rather than by commit, so a failure only an
    audit run meets reaches a person here.
    """
    if pr and trigger:
        fail("name a pull request or --trigger, not both")
    repo, root = _resolved()
    target = _target_pr(repo, root, pr, allow_closed=True)
    code = runs_status_flow(
        repo,
        root,
        wait=wait,
        interval=interval,
        timeout=timeout,
        trigger=trigger,
        pr=target,
    )
    if code:
        raise SystemExit(code)


#: The marks of a line that names a failure: pytest's short summary,
#: the runner's error annotations, and a verb's own refusal line.
_FAILURE_MARKS = ("FAILED ", "##[error]")


def failure_lines(log: str, *, limit: int = 40) -> list[str]:
    """The lines of *log* that name a failure, the first *limit* of them.

    A long leg buries pytest's ``FAILED`` summary hundreds of lines
    above its end, behind the coverage table, so a tail alone shows
    the exit code and not the test.
    """
    marks = (*_FAILURE_MARKS, f"{footman.prog()}: ")
    found = [line for line in log.splitlines() if any(mark in line for mark in marks)]
    return found[:limit]


def _format_annotation(annotation: Annotation, *, indent: str = "    ") -> list[str]:
    """Format one job annotation as lines, prefixed by *indent*."""
    location = ""
    if annotation.path:
        if annotation.start_line:
            span = (
                f"{annotation.start_line}-{annotation.end_line}"
                if annotation.end_line and annotation.end_line != annotation.start_line
                else str(annotation.start_line)
            )
            location = f"{annotation.path}:{span}: "
        else:
            location = f"{annotation.path}: "
    heading = f"{annotation.title}: " if annotation.title else ""
    prefix = f"[{annotation.level}] {location}{heading}"
    message_lines = annotation.message.splitlines() or [""]
    return [
        f"{indent}{prefix}{message_lines[0]}",
        *(f"{indent}  {extra}" for extra in message_lines[1:]),
    ]


def _read_annotations(repo: Repository, job: int) -> tuple[Annotation, ...]:
    """Read *job*'s annotations, degrading to empty where unsupported or unreadable."""
    try:
        return repo.checks.job_annotations(job)
    except (Unsupported, ForgeError):
        return ()


def logs_flow(
    repo: Repository,
    root: Path,
    *,
    lines: int = 80,
    failed_only: bool = True,
    trigger: str = "",
    pr: PullRequest | None = None,
) -> None:
    """Print the head commit's (or *pr*'s) job logs, failed jobs first and by default.

    The tail of each log, newest run first, so a red branch explains
    itself without leaving the terminal; structured job diagnostics
    (``Job.failure_reason`` and, where the forge supports
    ``job_annotations``, check-run annotations) come first so jobs
    that failed or were cancelled before producing a log still explain
    themselves. The log's failure lines
    (livery.workshop._ci_tasks.failure_lines) come before the tail
    when the tail does not reach them. With *trigger* the one run read
    is the newest of that trigger's workflow.
    """
    if pr is not None and trigger:
        fail("name a pull request or --trigger, not both")
    if trigger:
        runs = trigger_runs(repo, trigger, limit=1)
        subject = f"the {trigger} trigger"
    elif pr is not None:
        sha = pr.head_sha
        runs = repo.checks.runs(head_sha=sha)
        subject = f"PR #{pr.number} ({sha[:10]})"
    else:
        sha = _head_sha(repo, root)
        runs = repo.checks.runs(head_sha=sha)
        subject = sha[:10]
    if not runs:
        print(f"  no {trigger} runs" if trigger else f"  no runs for {subject}")
        return
    printed = 0
    for run in runs:
        for job in repo.checks.jobs(run.id):
            failed = job.conclusion not in ("", "success", "skipped")
            if failed_only and not failed:
                continue
            state = job.conclusion or job.status
            print(f"  {run.workflow} / {job.name}: {state}")
            printed += 1
            if job.failure_reason:
                print(f"    failure reason: {job.failure_reason}")
            try:
                log = repo.checks.job_log(job.id)
            except ForgeError as exc:
                # A running job's log is not stored yet; github answers
                # 404 from its blob store until the job completes, and a
                # job that never acquired a runner never writes one.
                log = ""
                log_error: int | str | None = exc.status or "error"
            else:
                log_error = None
            if failed or log_error is not None or not log:
                annotations = _read_annotations(repo, job.id)
                if annotations:
                    print("    annotations:")
                    for annotation in annotations:
                        for line in _format_annotation(annotation):
                            print(line)
            if log_error is not None:
                print(f"    log not available yet ({log_error})")
                continue
            tail = log.splitlines()[-lines:]
            named = [line for line in failure_lines(log) if line not in tail]
            if named:
                print("    failures named above the tail:")
                for line in named:
                    print(f"    {line}")
                print("    tail:")
            for line in tail:
                print(f"    {line}")
    if not printed:
        which = "failed " if failed_only else ""
        print(f"  no {which}jobs for {subject}")


@ci.task(name="logs", effect="query")
def ci_logs(
    pr: PullRef = "",
    lines: Annotated[int, doc("log lines per job, from the tail")] = 80,
    failed_only: Annotated[bool, doc("only jobs that did not succeed")] = True,
    trigger: Annotated[
        str,
        doc("read the newest run of this trigger instead"),
        suggest(_all_triggers, strict=False),
    ] = "",
) -> None:
    """Print the head commit's (or a numbered PR's) job logs, failed jobs by default.

    ``--trigger=audit`` prints the newest audit run's logs instead.
    """
    if pr and trigger:
        fail("name a pull request or --trigger, not both")
    repo, root = _resolved()
    target = _target_pr(repo, root, pr, allow_closed=True)
    logs_flow(
        repo,
        root,
        lines=lines,
        failed_only=failed_only,
        trigger=trigger,
        pr=target,
    )


#: Git ref stamped by ``audit-verdict`` on ``audit.yml`` when the full audit
#: suite succeeds on ``HEAD``. Zero-checkout ``audit.yml`` compares
#: ``refs/heads/<default_branch>`` against this ref.
AUDIT_VERDICT_REF = "refs/workshop/audit-verdict"

#: Grace period past a periodic trigger's cadence before ``ci.reconcile``
#: treats a scheduled workflow as dropped and dispatches a recovery run.
_OVERDUE_GRACE_HOURS = 6


@ci.task(name="plan")
def ci_plan(
    *,
    trigger: Annotated[
        str, doc("the CI trigger whose check legs to plan")
    ] = "pull-request",
    output: Annotated[
        str,
        doc("file to append the matrix and legs outputs to, such as $GITHUB_OUTPUT"),
    ] = "",
    emit_gitlab_child: Annotated[
        str, doc("write a rendered GitLab child pipeline YAML to this path")
    ] = "",
) -> None:
    """Plan the check matrix, per-leg tool subsets, and optional GitLab child pipeline.

    Runs read-only with zero git-ref writes: writes ``plan.json`` into
    ``.workshop/plan-meta/`` (uploaded as ephemeral artifact ``plan-meta``),
    emits ``matrix``, and ``legs`` for whether it holds any, to
    ``--output``, and spools its own Perfetto trace into ``plan-meta/_traces``
    so ``gate`` assembles the plan, every leg and itself on one timeline.
    """
    from livery.footman.profile import as_trace
    from livery.workshop._ci_context import run_context
    from livery.workshop._plan import plan_ci
    from livery.workshop._traces import plan_spool_dir, policy, spool

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    origin_us = round(time.time() * 1e6)
    started = time.perf_counter_ns()
    plan_ci(
        root,
        trigger=trigger,
        output=Path(output) if output else None,
        emit_gitlab_child=Path(emit_gitlab_child) if emit_gitlab_child else None,
        read_only=True,
    )
    dur_us = round((time.perf_counter_ns() - started) / 1000.0, 1)
    run = run_context()
    if run is not None and not run.is_fork_pr:
        kept, why = policy(root)
        if kept.profile and not why:
            trace_path = root / ".workshop" / "plan-trace.json"
            trace_path.parent.mkdir(parents=True, exist_ok=True)
            events = [
                {
                    "name": "ci.plan",
                    "cat": "task",
                    "ph": "X",
                    "pid": 1,
                    "tid": 1,
                    "ts": 0,
                    "dur": dur_us,
                }
            ]
            trace_path.write_text(as_trace(events, origin=origin_us), encoding="utf-8")
            spool(
                root,
                trace_path,
                job="plan",
                leg="plan",
                run=run,
                target_dir=plan_spool_dir(root),
            )


def audit_verdict_flow(
    repo: Repository,
    root: Path,
    *,
    job: str = "audit-verdict",
) -> None:
    """Verify every ``suite`` job of an ``audit`` run passed; stamp verdict ref."""
    from livery.workshop._ci_context import run_context
    from livery.workshop._fold import flush_audit_spools

    run = run_context()
    if run is None:
        fail("not a CI run: audit.verdict reads the run's jobs from the forge")
    runs = repo.checks.runs(head_sha=run.head_sha) if run.head_sha else ()
    forge_run = next((r for r in runs if str(r.id) == run.run_id), None)
    if forge_run is None:
        fail(f"the forge lists no run {run.run_id} for {run.head_sha[:12]}")
    jobs = tuple(repo.checks.jobs(forge_run.id))
    red, _unsettled = _judge_jobs(
        repo,
        forge_run,
        jobs,
        needs=("suite",),
        job=job,
        require_plan=False,
    )
    flush_audit_spools(root, run, partial=bool(red))
    if red:
        fail("the audit run is red:\n  " + "\n  ".join(red))
    print("  green: audit suite succeeded")
    if run.is_fork_pr:
        print("  fork PR: read-only mode, skipping audit verdict ref stamp")
        return
    try:
        git.call(root, "update-ref", AUDIT_VERDICT_REF, "HEAD")
        pushed = git.call(
            root, "push", "--force", "origin", f"HEAD:{AUDIT_VERDICT_REF}"
        )
        if pushed.code == 0:
            print(f"  stamped {AUDIT_VERDICT_REF} at {git.head_sha(root)[:12]}")
        else:
            detail = (pushed.stderr or pushed.stdout or "").strip()
            print(f"  audit verdict ref push skipped ({detail})")
    except git.GitError as exc:
        print(f"  audit verdict ref stamp skipped ({exc})")


audit_group = ci.group("audit", help="Audit workflow verbs", hidden=True)


@audit_group.task(name="verdict")
def ci_audit_verdict() -> None:
    """Judge the ``audit.yml`` suite jobs and stamp ``refs/workshop/audit-verdict``."""
    import os as _os

    repo, root = _resolved()
    audit_verdict_flow(repo, root, job=_os.environ.get("GITHUB_JOB", "audit-verdict"))


def _git_pathspecs(patterns: tuple[str, ...]) -> tuple[str, ...]:
    """Convert workflow path globs into git pathspecs (``:(glob)`` for wildcards)."""
    out: list[str] = []
    for raw in patterns:
        if raw.startswith(":("):
            out.append(raw)
        elif any(ch in raw for ch in ("*", "?", "[")):
            out.append(f":(glob){raw}")
        else:
            out.append(raw)
    return tuple(out)


def _parse_iso_utc(raw: str) -> object | None:
    from datetime import UTC, datetime

    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def reconcile_ci(
    repo: Repository,
    root: Path,
    *,
    now: object = None,
) -> list[str]:
    """Self-healing reconciliation run by ``maintenance.yml``.

    Performs three bounded checks:
    1. Overdue dropped-cron recovery with a >=6h grace window past cadence,
       active-run suppression, and period-completion stamp verification.
    2. Unstarted release-manifest fallback (non-queue workspaces only),
       honouring the zero-failed-runs no-infinite-retry rule.
    3. ~1s path-filtered workflow reconciliation via
       ``git diff --quiet <last_green_sha> HEAD -- <watch_paths>``.
    """
    from datetime import UTC, datetime, timedelta

    from livery.workshop._ci_generate import compiled_watch_paths
    from livery.workshop._contract import load_contract
    from livery.workshop._contract_keys import listed_extensions
    from livery.workshop._publish import MANIFESTS_DIR, read_manifest
    from livery.workshop._triggers import (
        CADENCE_HOURS,
        emitted_triggers,
        period_key,
        read_periodic_stamp,
    )

    current = now if isinstance(now, datetime) else datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    else:
        current = current.astimezone(UTC)

    contract = (
        load_contract(root / "workshop.toml")
        if (root / "workshop.toml").is_file()
        else {}
    )
    forge_tbl = contract.get("forge") or {}
    default_branch = str(forge_tbl.get("default-branch", "main") or "main")
    lines: list[str] = []
    dispatched: set[str] = set()
    grace = timedelta(hours=_OVERDUE_GRACE_HOURS)

    # 1. Overdue dropped-cron recovery (with 3 anti-double-run guards).
    for trig in emitted_triggers(root):
        if trig.name == "maintenance" or not trig.periodic_every:
            continue
        hours = CADENCE_HOURS.get(trig.periodic_every)
        if not hours:
            continue
        wf = trig.workflow
        try:
            runs = tuple(repo.checks.runs(workflow=wf, limit=20))
        except (ForgeError, Unsupported) as exc:
            lines.append(f"  reconcile: {wf}: skipped ({exc})")
            continue
        if any(r.status != "completed" for r in runs):
            lines.append(f"  reconcile: {wf}: active run in flight; skipped")
            continue
        stamp, _why = read_periodic_stamp(root, wf)
        current_period = period_key(trig.periodic_every, current)
        if stamp is not None and str(stamp.get("period", "")) == current_period:
            lines.append(
                f"  reconcile: {wf}: period {current_period} already completed"
            )
            continue
        last_dt = _parse_iso_utc(str(stamp.get("completed_at", ""))) if stamp else None
        if not isinstance(last_dt, datetime):
            for r in runs:
                if r.status == "completed" and r.created_at:
                    cand = _parse_iso_utc(r.created_at)
                    if isinstance(cand, datetime):
                        last_dt = cand
                        break
        threshold = timedelta(hours=hours) + grace
        if isinstance(last_dt, datetime) and (current - last_dt) <= threshold:
            lines.append(
                f"  reconcile: {wf}: within cadence+grace window; no recovery needed"
            )
            continue
        try:
            repo.checks.dispatch(wf, ref=default_branch)
        except (ForgeError, Unsupported) as exc:
            lines.append(f"  reconcile: {wf}: overdue dispatch failed ({exc})")
        else:
            dispatched.add(wf)
            lines.append(
                f"  reconcile: {wf}: overdue past {hours}h+{_OVERDUE_GRACE_HOURS}h"
                " grace; dispatched recovery run"
            )

    # 2. Unstarted release-manifest fallback (non-queue workspaces only).
    extensions = listed_extensions(contract) if contract else frozenset()
    manifests_dir = root / MANIFESTS_DIR
    if "queue" not in extensions and manifests_dir.is_dir():
        pending_shas: list[tuple[str, str]] = []
        for path in sorted(manifests_dir.glob("*.json")):
            try:
                pairs = read_manifest(path.read_text("utf-8"))
            except OSError:
                continue
            if not pairs:
                continue
            tags = [
                (
                    f"{member_dir}/v{version}"
                    if "/" in member_dir
                    else f"packages/{member_dir}/v{version}"
                )
                for member_dir, version in pairs
            ]
            if not tags:
                continue
            missing = [
                tag
                for tag in tags
                if git.call(
                    root, "rev-parse", "-q", "--verify", f"refs/tags/{tag}"
                ).code
                != 0
            ]
            if not missing:
                continue
            rel_path = path.relative_to(root).as_posix()
            try:
                squash_sha = git.run(
                    root, "log", "-n", "1", "--format=%H", "--", rel_path
                ).strip()
            except git.GitError:
                squash_sha = ""
            if squash_sha:
                pending_shas.append((rel_path, squash_sha))
        if pending_shas:
            try:
                rel_runs = tuple(repo.checks.runs(workflow="release.yml", limit=20))
            except (ForgeError, Unsupported) as exc:
                lines.append(f"  reconcile: release.yml: skipped ({exc})")
                rel_runs = ()
            else:
                if any(r.status != "completed" for r in rel_runs):
                    lines.append(
                        "  reconcile: release.yml: active run in flight; skipped"
                    )
                else:
                    for rel_path, squash_sha in pending_shas:
                        failed_same = any(
                            r.head_sha == squash_sha
                            and r.status == "completed"
                            and r.conclusion not in _GREEN
                            for r in rel_runs
                        )
                        if failed_same:
                            lines.append(
                                f"  reconcile: release.yml: {rel_path} at"
                                f" {squash_sha[:10]} already failed; not retrying"
                            )
                            continue
                        try:
                            repo.checks.dispatch(
                                "release.yml",
                                ref=default_branch,
                                inputs={"ref": squash_sha},
                            )
                        except (ForgeError, Unsupported) as exc:
                            lines.append(
                                f"  reconcile: release.yml: dispatch failed ({exc})"
                            )
                        else:
                            dispatched.add("release.yml")
                            lines.append(
                                f"  reconcile: release.yml: dispatched unstarted"
                                f" release for {rel_path} at {squash_sha[:10]}"
                            )
                            break

    # 3. ~1s missed/failed path-filtered workflow reconciliation.
    head_sha = ""
    try:
        head_sha = git.head_sha(root)
    except git.GitError:
        head_sha = ""
    if head_sha and (root / "workshop.toml").is_file():
        watched = compiled_watch_paths(root)
        for wf, paths in sorted(watched.items()):
            if wf in dispatched or not paths:
                continue
            try:
                runs = tuple(repo.checks.runs(workflow=wf, limit=20))
            except (ForgeError, Unsupported) as exc:
                lines.append(f"  reconcile: {wf}: skipped ({exc})")
                continue
            if any(r.status != "completed" for r in runs):
                lines.append(f"  reconcile: {wf}: active run in flight; skipped")
                continue
            last_green = next(
                (
                    r
                    for r in runs
                    if r.status == "completed"
                    and r.conclusion == "success"
                    and (not r.ref or _short_ref(r.ref) == default_branch)
                    and r.head_sha
                ),
                None,
            )
            if last_green is None or last_green.head_sha == head_sha:
                continue
            diff = git.call(
                root,
                "diff",
                "--quiet",
                last_green.head_sha,
                head_sha,
                "--",
                *_git_pathspecs(paths),
            )
            if diff.code == 1:
                try:
                    repo.checks.dispatch(wf, ref=default_branch)
                except (ForgeError, Unsupported) as exc:
                    lines.append(
                        f"  reconcile: {wf}: path-drift dispatch failed ({exc})"
                    )
                else:
                    dispatched.add(wf)
                    lines.append(
                        f"  reconcile: {wf}: watched paths changed since"
                        f" {last_green.head_sha[:10]}; dispatched"
                    )
    # 4. Expired LIVERY_SKIP_RUNNERS cleanup + main re-proof.
    from livery.workshop._degrade import (
        SKIP_RUNNERS_VAR,
        active_degraded_runners,
        parse_degraded_runners,
    )

    variables = getattr(repo, "variables", None)
    if variables is not None and not active_degraded_runners(root, now=current):
        try:
            raw_skip = (variables.get(SKIP_RUNNERS_VAR) or "").strip()
        except (ForgeError, Unsupported, OSError):
            raw_skip = ""
        if raw_skip and not parse_degraded_runners(
            raw_skip, now=current, warn=lambda _msg: None
        ):
            try:
                variables.delete(SKIP_RUNNERS_VAR)
                lines.append(f"  reconcile: cleared expired {SKIP_RUNNERS_VAR}")
            except (ForgeError, Unsupported, OSError) as exc:
                lines.append(
                    f"  reconcile: could not clear expired {SKIP_RUNNERS_VAR} ({exc})"
                )
            else:
                reprove_note = _reprove_main_after_degrade(
                    repo, root, default_branch=default_branch
                )
                if reprove_note:
                    lines.append(f"  reconcile: {reprove_note}")
    if not lines:
        lines.append("  reconcile: all workflows current")
    return lines


@ci.task(name="reconcile")
def ci_reconcile() -> None:
    """Recover dropped crons, unstarted releases, and missed path-filtered runs."""
    repo, root = _resolved()
    for line in reconcile_ci(repo, root):
        print(line)


@ci.task(name="run")
def ci_run(
    *,
    trigger: Annotated[
        str, doc("the trigger: pull-request, merge, audit, maintenance, or release")
    ],
    job: Annotated[str, doc("the trigger's job this runner executes")],
    os: Annotated[str, doc("the matrix runner label, on a matrix job")] = "",
    python: Annotated[str, doc("the matrix python, on a matrix job")] = "",
    shard: Annotated[
        str, doc("the leg's shard, <i>of<n>, on a check leg the contract splits")
    ] = "",
) -> None:
    """Run one job of a trigger: every task scheduled there, in order.

    The one verb the emitted workflows call, once per job. What the
    job does is data: the workshop's builtin schedule plus the
    contract's ``[[ci.tasks]]`` entries. A push to main promotes
    ``pull-request`` to ``merge``, so the shell spells no decision. On
    a check leg the contract splits, ``--shard=2of4`` names the shard
    this job runs as: it ends the leg's label and the job's display
    name, and the walk runs that shard's share; without it the job
    runs as one shard of one. A person may run a job by hand; the
    tasks that only CI may do refuse or fail open on their own.
    """
    from livery.workshop._triggers import run_trigger

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    try:
        run_trigger(root, trigger, job, os_label=os, python=python, shard=shard)
    finally:
        note = sweep_tool_store()
        if note:
            print(f"  {note}")
        unseal_ephemeral_tool_store()
        for cache_note in prepare_extension_caches(root, ephemeral_only=True):
            print(f"  {cache_note}")


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _store_is_persistent(environ: Mapping[str, str]) -> bool:
    from livery.footman import directory_variable
    from livery.workshop._variables import RUNNER_CACHE_VAR

    if environ.get(RUNNER_CACHE_VAR, "").strip():
        return True
    data_raw = environ.get(directory_variable("DATA_DIR"), "").strip()
    temp_raw = environ.get("RUNNER_TEMP", "").strip()
    if data_raw and temp_raw:
        return not _is_within(Path(data_raw), Path(temp_raw))
    return bool(environ.get("GITEA_ACTIONS"))


def sweep_tool_store(environ: dict[str, str] | None = None) -> str:
    """Sweep the tool store on an ephemeral Actions job before post-job save.

    A tool's archive stays in the store as an object once its tree is
    extracted and named, and nothing reaches it again: the tree is what
    a pinned version runs from. Ephemeral jobs save the store, so those
    objects would ride in every archive and cost every restore.
    Persistent runners (setting ``WORKSHOP_RUNNER_CACHE_DIR``, placing
    ``FOOTMAN_DATA_DIR`` outside ``RUNNER_TEMP``, or Gitea runners
    without a temp-scoped store) keep their store whole.
    A failed sweep is named and never decides the job.
    """
    import os as _os

    found = _os.environ if environ is None else environ
    if not found.get("GITHUB_ACTIONS"):
        return ""
    if _store_is_persistent(found):
        return (
            "tool store: kept whole; this runner shares it across jobs and saves none"
        )
    from livery.workshop._tools import _home  # pyright: ignore[reportPrivateUsage]

    removed, error = _home().sweep()
    if error:
        return f"tool store: sweep failed ({error}); the archive saves unswept"
    return f"tool store: {removed} unreached object(s) swept before the save"


def unseal_ephemeral_tool_store(
    environ: Mapping[str, str] | None = None,
) -> int:
    """Restore owner-write bits on ephemeral Gitea toolroom view dirs for cleanup.

    On Gitea ``act_runner`` ``hostexecutor`` jobs where ``FOOTMAN_DATA_DIR``
    lives under ``RUNNER_TEMP``, Go's ``os.RemoveAll`` fails with permission
    denied when removing ``0o555`` sealed toolroom view directories.
    """
    import os as _os

    from livery.footman import directory_variable

    found = _os.environ if environ is None else environ
    if not found.get("GITEA_ACTIONS") or _store_is_persistent(found):
        return 0
    data_raw = found.get(directory_variable("DATA_DIR"), "").strip()
    if not data_raw:
        return 0
    tools_dir = Path(data_raw) / "toolroom" / "tools"
    if not tools_dir.is_dir():
        return 0
    unsealed = 0
    for dirpath, _dirnames, _filenames in _os.walk(tools_dir):
        try:
            mode = _os.stat(dirpath).st_mode
            if mode & 0o200 == 0:
                _os.chmod(dirpath, (mode & 0o777) | 0o200)
                unsealed += 1
        except OSError:
            continue
    return unsealed


@dataclass(frozen=True)
class CacheHandler:
    """Normalized cache preparation and pruning handler for CI and doctor."""

    key_prefix: str
    env: str
    path: str = ""
    prepare: Callable[[Path], str] | None = None
    prune: Callable[[Path], None] | None = None


def prepare_uv_cache(cache_dir: Path) -> str:
    """Prune editable/build entries from *cache_dir* while keeping PyPI wheels."""
    editables, builds = prune_uv_cache_editables(cache_dir)
    return (
        f"uv-cache: pruned {editables} editable and {builds} build"
        " entry(s); prebuilt wheels kept"
    )


def _prune_uv_cache_dir(cache_dir: Path) -> None:
    """Prune unreferenced entries from *cache_dir* using the locked ``uv``."""
    import os as _os

    import livery.tools as tools

    tools.uv.opts(recorded=False, env={**_os.environ, "UV_CACHE_DIR": str(cache_dir)})(
        "cache", "prune"
    )


def cache_handlers(
    root: Path | None,
    *,
    include_uv: bool = True,
) -> tuple[CacheHandler, ...]:
    """Return active extension ``[ci.cache]`` handlers, plus builtin ``uv``."""
    handlers: list[CacheHandler] = []
    seen_prefixes: set[str] = set()
    if root is not None and (root / "workshop.toml").is_file():
        from livery.workshop import _sdk_host
        from livery.workshop._composition import closure
        from livery.workshop._extensions import installed_declaration, installed_set

        active = closure(tuple(sorted(installed_set(root))), installed_declaration)
        for ext in sorted(active):
            decl = installed_declaration(ext)
            if decl is None or decl.ci_cache is None:
                continue
            meta = decl.ci_cache
            if meta.key_prefix in seen_prefixes:
                continue
            from livery.workshop_sdk import is_host_bound

            seen_prefixes.add(meta.key_prefix)
            raw_prep = meta.prepare
            prep_fn: Callable[[Path], str] | None = None
            if raw_prep is not None:

                def _make_prep(
                    fn: Callable[[Path], str], ext_name: str
                ) -> Callable[[Path], str]:
                    def _wrapped_prep(target_dir: Path) -> str:
                        if root is None or is_host_bound():
                            return fn(target_dir)
                        with _sdk_host.bind_workshop_host(root, extension=ext_name):
                            return fn(target_dir)

                    return _wrapped_prep

                prep_fn = _make_prep(raw_prep, ext)
            elif (
                decl.ecosystem_action is not None
                and "cache.prepare" in decl.ecosystem_actions
            ):
                prep_fn = _sdk_host.make_ecosystem_cache_handler(
                    root, ext, decl.ecosystem_action, "cache.prepare"
                )
            raw_prune = meta.prune
            prune_fn: Callable[[Path], None] | None = None
            if raw_prune is not None:

                def _make_prune(
                    fn: Callable[[Path], None], ext_name: str
                ) -> Callable[[Path], None]:
                    def _wrapped_prune(target_dir: Path) -> None:
                        if root is None or is_host_bound():
                            fn(target_dir)
                            return
                        with _sdk_host.bind_workshop_host(root, extension=ext_name):
                            fn(target_dir)

                    return _wrapped_prune

                prune_fn = _make_prune(raw_prune, ext)
            elif (
                decl.ecosystem_action is not None
                and "cache.prune" in decl.ecosystem_actions
            ):
                prune_fn = _sdk_host.make_ecosystem_cache_pruner(
                    root, ext, decl.ecosystem_action, "cache.prune"
                )
            handlers.append(
                CacheHandler(
                    key_prefix=meta.key_prefix,
                    env=meta.env,
                    path=meta.path,
                    prepare=prep_fn,
                    prune=prune_fn,
                )
            )
    if include_uv and "uv" not in seen_prefixes:
        handlers.append(
            CacheHandler(
                key_prefix="uv",
                env="UV_CACHE_DIR",
                prepare=prepare_uv_cache,
                prune=_prune_uv_cache_dir,
            )
        )
    return tuple(handlers)


def prepare_extension_caches(
    root: Path | None,
    environ: Mapping[str, str] | None = None,
    *,
    ephemeral_only: bool = False,
    include_uv: bool = False,
    overrides: Mapping[str, str] | None = None,
) -> list[str]:
    """Run declared ``[ci.cache] prepare`` hooks (and optionally ``uv``)."""
    import os as _os

    from livery.workshop._variables import RUNNER_CACHE_VAR

    found = _os.environ if environ is None else environ
    runner_cache = found.get(RUNNER_CACHE_VAR, "").strip()
    runner_temp = found.get("RUNNER_TEMP", "").strip()
    ephemeral_roots: list[Path] = []
    if root is not None:
        ephemeral_roots.append(root / ".workshop")
    if runner_temp:
        ephemeral_roots.append(Path(runner_temp))

    notes: list[str] = []
    for handler in cache_handlers(root, include_uv=include_uv):
        if handler.prepare is None:
            continue
        raw_override = (overrides or {}).get(handler.key_prefix, "").strip()
        raw_target = raw_override or (
            found.get(handler.env, "").strip() if handler.env else ""
        )
        if not raw_target:
            if not handler.path or "{place}" in handler.path or root is None:
                if handler.key_prefix == "uv":
                    notes.append("uv-cache: UV_CACHE_DIR unset; nothing to prune")
                continue
            target = root / handler.path
        else:
            target = Path(raw_target)
        if not target.is_dir():
            if handler.key_prefix == "uv":
                notes.append(f"uv-cache: {target} absent; nothing to prune")
            continue
        if ephemeral_only:
            if runner_cache and _is_within(target, Path(runner_cache)):
                continue
            if not any(_is_within(target, base) for base in ephemeral_roots):
                continue
        result = handler.prepare(target)
        if result:
            notes.append(result)
    return notes


def _conclusion_words(repo: Repository, run: Run, job: Job) -> str:
    """A red job's conclusion, with the run that superseded a cancelled one named."""
    words = job.conclusion or job.status
    if job.conclusion != "cancelled":
        return words
    from livery.workshop._runs import successor

    found = successor(repo, run)
    if found is None:
        return "cancelled; no newer run for this head or its pull request is known"
    where = (
        "for the same head"
        if found.same_head
        else f"for the moved head {found.run.head_sha[:12]}"
    )
    return f"cancelled, superseded by run {found.run.id} {where}"


def _verified_plan(root: Path | None, run_id: str) -> object | None:
    """Return `VerifiedPlan` in ``plan-meta/plan.json`` matching HEAD's tree."""
    if root is None or not run_id:
        return None
    from livery.workshop._proved import head_tree_id
    from livery.workshop._shard import read_verified_plan

    tree_id = head_tree_id(root)
    if not tree_id:
        return None
    verified, why = read_verified_plan(root, run_id)
    if why or verified is None or verified.tree != tree_id:
        return None
    return verified


def _verified_skip(root: Path | None, run_id: str) -> bool:
    """Whether *run_id*'s plan verified HEAD's tree and skipped check legs."""
    return _verified_plan(root, run_id) is not None


def _narrowed_plan(root: Path | None, run_id: str) -> object | None:
    """Return `NarrowedPlan` in ``plan-meta/plan.json`` matching HEAD's tree."""
    if root is None or not run_id:
        return None
    from livery.workshop._proved import head_tree_id
    from livery.workshop._shard import read_narrowed_plan

    tree_id = head_tree_id(root)
    if not tree_id:
        return None
    narrowed, why = read_narrowed_plan(root, run_id)
    if why or narrowed is None or narrowed.tree != tree_id:
        return None
    return narrowed


#: Seconds between polls when a needed job still reports non-completed.
_VERDICT_SETTLE_INTERVAL = 5.0

#: Maximum seconds ``ci.verdict`` waits for stale non-completed job status to settle.
_VERDICT_SETTLE_TIMEOUT = 60.0


def _matrix_tokens(job_name: str, needed: str) -> frozenset[str]:
    """Comma-separated matrix values from ``check (a, b)`` or ``check: [a, b]``."""
    for prefix, suffix in ((f"{needed} (", ")"), (f"{needed}: [", "]")):
        if job_name.startswith(prefix) and job_name.endswith(suffix):
            inner = job_name[len(prefix) : -len(suffix)]
            return frozenset(part.strip() for part in inner.split(",") if part.strip())
    return frozenset()


def _judge_jobs(
    repo: Repository,
    forge_run: Run,
    jobs: tuple[Job, ...],
    *,
    needs: tuple[str, ...],
    job: str,
    require_plan: bool = False,
    planned: tuple[str, ...] | None = None,
) -> tuple[list[str], tuple[str, ...]]:
    """Judge one ``jobs`` snapshot: ``(red_lines, unsettled_needed_names)``.

    *planned* holds the names of the legs the run's plan started. A needed
    job with planned legs passes only when the forge lists every one of
    them as a success, so a leg that never started is red; one the plan
    started no leg of may be absent or skipped. Without a plan every needed
    job must be there.

    ``unsettled_needed_names`` is non-empty only when every red line is a
    needed job (or ``plan`` when required) still reporting a non-terminal
    status (``running`` or ``queued``). Any terminal failure or missing job
    clears it so the caller stops immediately rather than polling.
    """
    red: list[str] = []
    unsettled: list[str] = []
    terminal_red = False

    def _record(found: Job, *, allow_skipped: bool = False) -> None:
        nonlocal terminal_red
        if found.status != "completed":
            unsettled.append(found.name)
            red.append(f"{found.name}: {_conclusion_words(repo, forge_run, found)}")
            return
        allowed = ("success", "skipped") if allow_skipped else ("success",)
        if found.conclusion not in allowed:
            terminal_red = True
            red.append(f"{found.name}: {_conclusion_words(repo, forge_run, found)}")

    if require_plan:
        plan_jobs = [j for j in jobs if j.name == "plan"]
        if not plan_jobs:
            terminal_red = True
            red.append("plan: not among the run's jobs")
        for found in plan_jobs:
            _record(found)
    for needed in needs:
        prefixes = (f"{needed} (", f"{needed}: [")
        matching = [j for j in jobs if j.name == needed or j.name.startswith(prefixes)]
        if planned is not None:
            expected = [
                name for name in planned if name == needed or name.startswith(prefixes)
            ]
            listed = {j.name for j in matching}
            for name in expected:
                if name not in listed:
                    terminal_red = True
                    red.append(f"{name}: not among the run's jobs")
            for found in matching:
                _record(found, allow_skipped=not expected)
            continue
        if not matching:
            terminal_red = True
            red.append(f"{needed}: not among the run's jobs")
        for found in matching:
            _record(found)
    for found in jobs:
        if found.name == job or any(line.startswith(found.name) for line in red):
            continue
        if found.status == "completed" and found.conclusion not in (
            "success",
            "skipped",
        ):
            terminal_red = True
            red.append(f"{found.name}: {found.conclusion}")
    return red, () if terminal_red else tuple(unsettled)


def _evaluate_verdict(
    repo: Repository,
    *,
    needs: tuple[str, ...],
    job: str,
    root: Path | None = None,
    settle_interval: float = _VERDICT_SETTLE_INTERVAL,
    settle_timeout: float = _VERDICT_SETTLE_TIMEOUT,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> tuple[list[str], tuple[Job, ...], bool, object | None]:
    """Evaluate the run's verdict: ``(red_lines, jobs, verified_skip, narrowed)``."""
    import os as _os

    from livery.workshop._ci_context import is_main_push, run_context
    from livery.workshop._shard import NarrowedPlan, VerifiedPlan, read_planned_jobs
    from livery.workshop._triggers import main_check_policy
    from livery.workshop._variants import BASE_LEG

    run = run_context()
    if run is None:
        return (
            ["not a CI run: the verdict reads the run's jobs from the forge"],
            (),
            False,
            None,
        )
    # The docs build is a step of a leg, and the collapsed form runs every
    # step in the one job `test`.
    needs = tuple(n for n in needs if n != "docs")
    if _os.environ.get("WORKSHOP_COLLAPSED_CHECK") == "1":
        needs = tuple(n for n in needs if n != BASE_LEG)
    main_check_never = (
        root is not None and is_main_push(run) and main_check_policy(root) == "never"
    )
    raw_verified = _verified_plan(root, run.run_id)
    verified_plan = raw_verified if isinstance(raw_verified, VerifiedPlan) else None
    verified_skip = main_check_never or verified_plan is not None
    raw_narrowed = (
        None if verified_plan is not None else _narrowed_plan(root, run.run_id)
    )
    narrowed = raw_narrowed if isinstance(raw_narrowed, NarrowedPlan) else None
    planned: tuple[str, ...] | None = None
    if main_check_never:
        planned = ()
    elif root is not None and run.run_id:
        planned, _plan_why = read_planned_jobs(root, run.run_id)
        if verified_plan is None and narrowed is None and planned == ():
            # A plan for another tree, which decides nothing about this one.
            planned = None
    require_plan = planned is not None and not main_check_never
    from livery.forge import Run as _ForgeRun

    active_run = run
    forge_run: _ForgeRun | None = None
    last_red: list[str] = []
    last_jobs: tuple[Job, ...] = ()

    def _poll() -> tuple[list[str], tuple[Job, ...]] | Pending:
        nonlocal forge_run, last_red, last_jobs
        if forge_run is None:
            runs = (
                repo.checks.runs(head_sha=active_run.head_sha)
                if active_run.head_sha
                else ()
            )
            forge_run = next((r for r in runs if str(r.id) == active_run.run_id), None)
            if forge_run is None:
                return (
                    [
                        f"the forge lists no run {active_run.run_id}"
                        f" for {active_run.head_sha[:12]}"
                    ],
                    (),
                )
        jobs = tuple(repo.checks.jobs(forge_run.id))
        red, unsettled = _judge_jobs(
            repo,
            forge_run,
            jobs,
            needs=needs,
            job=job,
            require_plan=require_plan,
            planned=planned,
        )
        last_red, last_jobs = red, jobs
        if unsettled and settle_timeout > 0:
            listed = ", ".join(unsettled)
            return Pending(
                "  verdict: waiting for forge to settle completed job status: "
                f"{listed}",
                key=f"unsettled:{listed}",
            )
        return red, jobs

    try:
        red, jobs = follow(
            repo if hasattr(repo, "rate_budget") else None,
            _poll,
            subject="ci.verdict",
            interval=settle_interval,
            timeout=settle_timeout,
            quiet=None,
            retried=(ForgeError,),
            clock=clock,
            sleep=sleep,
        )
    except FollowTimedOut:
        red, jobs = last_red, last_jobs
    except ForgeUnreachable as exc:
        red, jobs = [exc.line], last_jobs
    if forge_run is None:
        return red, jobs, False, None
    return red, jobs, verified_skip, narrowed


def verdict_flow(
    repo: Repository,
    *,
    needs: tuple[str, ...],
    job: str,
    root: Path | None = None,
    settle_interval: float = _VERDICT_SETTLE_INTERVAL,
    settle_timeout: float = _VERDICT_SETTLE_TIMEOUT,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> list[str]:
    """The red jobs of this run among *needs*, and any other red job; empty is green.

    A needed job is matched by name or, for a matrix job, by its
    display name's prefix (``check (ubuntu-latest, 3.14)`` answers to
    ``check``). A needed job the forge does not list at all counts as
    red: the verdict never passes on a job it could not see. When
    ``plan/<run_id>`` carries a verified-tree early-out or PR narrowing
    plan matching HEAD's tree, the plan must have succeeded and a needed
    job it started no leg of may be skipped. When no terminal failure is
    present and one or more needed jobs still report a non-terminal status,
    polls via
    [livery.workshop.follow][] for up to *settle_timeout* seconds so a
    stale forge listing after a completed job or rerun settles before
    declaring red.
    """
    red, _jobs, _verified, _narrowed = _evaluate_verdict(
        repo,
        needs=needs,
        job=job,
        root=root,
        settle_interval=settle_interval,
        settle_timeout=settle_timeout,
        clock=clock,
        sleep=sleep,
    )
    return red


def _stamp_green_tree(
    root: Path,
    jobs: tuple[Job, ...],
    *,
    narrowed: object | None = None,
) -> None:
    """Stamp ``proved/trees/<head_tree>.json`` after a green verdict; fails open."""
    from livery.workshop._ci_context import run_context
    from livery.workshop._plan import main_expected_legs
    from livery.workshop._proved import (
        QUEUE_BATCHES,
        TREES,
        head_tree_id,
        is_queue_branch,
        leg_base,
        read_batch_provenance,
        stamp_batch_proved_trees,
        stamp_proved_tree,
    )
    from livery.workshop._shard import NarrowedPlan, platform_leg
    from livery.workshop._speed import leg_label

    run = run_context()
    if run is None or not run.run_id:
        return
    if run.is_fork_pr:
        print("  fork PR: read-only mode, skipping state-store writes")
        return
    tree_id = head_tree_id(root)
    if not tree_id:
        return
    narrowed_plan = narrowed if isinstance(narrowed, NarrowedPlan) else None
    from livery.workshop._degrade import active_degraded_runners, is_degradable_run
    from livery.workshop._proved import (
        _known_runners_for_root,
        non_degraded_legs,
        read_proved_tree,
    )
    from livery.workshop._runners import runner_of_leg
    from livery.workshop._speed import platform_display

    known_runners = _known_runners_for_root(root)
    all_main_legs = main_expected_legs(root)
    actually_proved: set[str] = set()
    if narrowed_plan is None or not narrowed_plan.skip_check:
        actually_proved = {
            platform_leg(leg_label(platform_display(j.name)))
            for j in jobs
            if (j.name == "test" or j.name.startswith(("test (", "test: [")))
            and j.status == "completed"
            and j.conclusion == "success"
        }
        if "test" in actually_proved:
            actually_proved.discard("test")
            actually_proved.update(all_main_legs)

    degraded_runners: tuple[str, ...] = ()
    degraded_set: set[str] = set()
    if is_degradable_run(run.event, run.ref):
        from livery.workshop._shard import read_degraded_runners

        planned_degraded, _plan_why = read_degraded_runners(
            root, run.run_id, expected_tree=tree_id
        )
        degraded_set.update(planned_degraded)
        degraded_set.update(entry.runner for entry in active_degraded_runners(root))
        degraded_runners = tuple(
            sorted(
                runner
                for runner in degraded_set
                if not any(
                    runner_of_leg(leg, known_runners) == runner
                    for leg in actually_proved
                )
            )
        )

    raw_branch = run.head_ref or run.ref.removeprefix("refs/heads/")
    queue_prov = None
    if is_queue_branch(raw_branch):
        target_store = state_store(root)
        with git.remote_snapshot(target_store, fetch=(QUEUE_BATCHES.name, TREES.name)):
            prov, prov_why = read_batch_provenance(root, raw_branch, store=target_store)
        if not prov_why and prov is not None:
            queue_prov = prov

    # Carry unrun legs onto proved/trees for narrowed PRs or queue batches
    # (no-check or platform-neutral) ONLY when the base commit's git tree is
    # already proved and non-degraded for those legs, and never carry degraded
    # runners' legs.
    carried_legs: set[str] = set()
    if narrowed_plan is not None and (
        narrowed_plan.skip_check or narrowed_plan.tier == "platform-neutral"
    ):
        unrun_candidates = {
            leg
            for leg in all_main_legs
            if leg not in actually_proved
            and runner_of_leg(leg, known_runners) not in degraded_set
        }
        base_sha = ""
        if unrun_candidates:
            if run.base_ref:
                try:
                    base_sha = git.merge_base(root, run.base_ref)
                except git.GitError:
                    base_sha = ""
            elif queue_prov is not None and queue_prov.base_sha:
                base_sha = queue_prov.base_sha
        if unrun_candidates and base_sha:
            base_tree = ""
            try:
                base_tree = git.object_id(root, f"{base_sha}:")
            except git.GitError:
                base_tree = ""
            if base_tree:
                target_store = state_store(root)
                base_stamp, base_why = read_proved_tree(
                    root, base_tree, store=target_store
                )
                if base_stamp is None and not base_why:
                    with git.remote_snapshot(target_store, fetch=(TREES.name,)):
                        base_stamp, base_why = read_proved_tree(
                            root, base_tree, store=target_store
                        )
                if base_stamp is not None and not base_why:
                    base_valid = non_degraded_legs(
                        base_stamp, known_runners=known_runners
                    )
                    carried_legs = unrun_candidates & base_valid

    stamp_legs = sorted(actually_proved | carried_legs)
    if not stamp_legs:
        if narrowed_plan is not None and (
            narrowed_plan.skip_check or not narrowed_plan.tests
        ):
            print(
                f"  proved: tree {tree_id[:12]} not stamped"
                " (merge base tree is not proved for unrun legs)"
            )
        return
    branch = leg_base(run)
    sha = run.head_sha or git.head_sha(root)
    from livery.workshop._proved import clear_ratchet_series, read_ratchet_series

    ratchet_series = read_ratchet_series(root) or None
    if (
        is_queue_branch(raw_branch)
        and queue_prov is not None
        and queue_prov.expected_trees
    ):
        target_store = state_store(root)
        member_trees = tuple(t for t in queue_prov.expected_trees if t and t != tree_id)
        with git.remote_snapshot(target_store, fetch=(TREES.name,)):
            why = stamp_batch_proved_trees(
                root,
                tip_tree=tree_id,
                member_trees=member_trees,
                branch=branch,
                run_id=run.run_id,
                sha=sha,
                legs=stamp_legs,
                degraded=degraded_runners,
                ratchet_series=ratchet_series,
                store=target_store,
            )
        clear_ratchet_series(root)
        if why:
            print(f"  proved: batch tree {tree_id[:12]} not stamped ({why})")
        else:
            print(
                f"  proved: stamped batch tree {tree_id[:12]}"
                f" (+{len(member_trees)} member tree(s), {branch},"
                f" {len(stamp_legs)} leg(s))"
            )
        return
    why = stamp_proved_tree(
        root,
        tree_id=tree_id,
        branch=branch,
        run_id=run.run_id,
        sha=sha,
        legs=stamp_legs,
        degraded=degraded_runners,
        ratchet_series=ratchet_series,
    )
    clear_ratchet_series(root)
    if why:
        print(f"  proved: tree {tree_id[:12]} not stamped ({why})")
    else:
        degraded_note = (
            f"; degraded, skipped: {', '.join(degraded_runners)}"
            if degraded_runners
            else ""
        )
        print(
            f"  proved: stamped tree {tree_id[:12]} ({branch},"
            f" {len(stamp_legs)} leg(s){degraded_note})"
        )


def _emit_security_pr_warning(root: Path) -> None:
    """Emit a read-only warning annotation on PRs touching privileged boundaries."""
    from livery.workshop._ci_context import run_context
    from livery.workshop._governance import explain_privileged_diff

    run = run_context()
    if run is None or run.event != "pull_request" or not run.base_ref:
        return
    try:
        reasons = explain_privileged_diff(root, f"origin/{run.base_ref}")
    except Exception:
        return
    if not reasons:
        return
    detail = "; ".join(reasons)
    if run.forge == "github":
        print(f"::warning title=Security-sensitive PR::{detail}")
    else:
        print(f"  warning: Security-sensitive PR: {detail}")


def _wake_gitlab_queue(repo: Repository, root: Path) -> None:
    """Wake ``queue.yml`` on GitLab after a green ``livery-queue/*`` child gate."""
    from livery.workshop._ci_context import run_context
    from livery.workshop._contract import load_contract
    from livery.workshop._proved import is_queue_branch

    run = run_context()
    if run is None or run.forge != "gitlab" or run.is_fork_pr:
        return
    raw_branch = run.head_ref or run.ref.removeprefix("refs/heads/")
    if not is_queue_branch(raw_branch):
        return
    contract = (
        load_contract(root / "workshop.toml")
        if (root / "workshop.toml").is_file()
        else {}
    )
    default_branch = str(
        (contract.get("forge") or {}).get("default-branch", "main") or "main"
    )
    try:
        repo.checks.dispatch(
            "queue.yml", ref=default_branch, inputs={"workflow": "queue.yml"}
        )
    except (ForgeError, Unsupported) as exc:
        print(f"  queue wake skipped ({exc})")


@ci.task(name="verdict", hidden=True)
def ci_verdict(
    *,
    needs: Annotated[str, doc("the jobs this verdict requires, comma-separated")] = "",
) -> None:
    """Judge the run: green when every needed job succeeded, red naming the rest.

    Runs in the gate job, the one required context, after the jobs
    it needs have completed. It asks the forge for the run's jobs, so
    the YAML carries no expression over them; a job it cannot see is
    red, never assumed. On a green verdict whose check legs ran (or
    were legitimately narrowed on a PR), stamps HEAD's git tree id on
    ``proved/trees`` so an up-to-date merge to ``main`` can early-out
    its check matrix.
    """
    import os as _os

    repo, root = _resolved()
    _emit_security_pr_warning(root)
    names = tuple(name.strip() for name in needs.split(",") if name.strip())
    red, jobs, verified_skip, narrowed = _evaluate_verdict(
        repo,
        needs=names,
        job=_os.environ.get("GITHUB_JOB", "gate"),
        root=root,
    )
    if red:
        fail("the run is red:\n  " + "\n  ".join(red))
    print(f"  green: {', '.join(names) or 'every job'} succeeded")
    if not verified_skip:
        _stamp_green_tree(root, jobs, narrowed=narrowed)
    else:
        _stamp_verified_queue_members(root)
    _wake_gitlab_queue(repo, root)


def _stamp_verified_queue_members(root: Path) -> None:
    """Stamp missing ``batch-member`` rows on a proved-tree queue early-out."""
    from livery.workshop._ci_context import run_context
    from livery.workshop._proved import (
        PROVED_TREE_DIRECT,
        QUEUE_BATCHES,
        TREES,
        head_tree_id,
        is_queue_branch,
        read_batch_provenance,
        read_proved_tree,
        stamp_batch_proved_trees,
    )

    run = run_context()
    if run is None or run.is_fork_pr:
        return
    raw_branch = run.head_ref or run.ref.removeprefix("refs/heads/")
    if not is_queue_branch(raw_branch):
        return
    tree_id = head_tree_id(root)
    if not tree_id:
        return
    target_store = state_store(root)
    with git.remote_snapshot(target_store, fetch=(QUEUE_BATCHES.name, TREES.name)):
        prov, prov_why = read_batch_provenance(root, raw_branch, store=target_store)
        if prov_why or prov is None or not prov.expected_trees:
            return
        member_trees = tuple(t for t in prov.expected_trees if t and t != tree_id)
        if not member_trees:
            return
        tip_stamp, tip_why = read_proved_tree(root, tree_id, store=target_store)
        if tip_why or tip_stamp is None or tip_stamp.kind != PROVED_TREE_DIRECT:
            return
        missing_members = [
            mt
            for mt in member_trees
            if read_proved_tree(root, mt, store=target_store)[0] is None
        ]
        if not missing_members:
            return
        why = stamp_batch_proved_trees(
            root,
            tip_tree=tree_id,
            member_trees=missing_members,
            branch=tip_stamp.branch,
            run_id=tip_stamp.run,
            sha=tip_stamp.sha,
            legs=tip_stamp.legs,
            degraded=tip_stamp.degraded,
            store=target_store,
        )
    if why:
        print(f"  proved: batch member trees not stamped ({why})")
    else:
        print(
            f"  proved: stamped {len(missing_members)} batch-member tree(s)"
            f" referencing proved tree {tree_id[:12]}"
        )


def leg_flow(root: Path, *, job: str, trace: Path) -> None:
    """Put this leg's row and its spool on its per-run ref; red when the write fails."""
    from livery.workshop._ci_context import run_context
    from livery.workshop._metrics import put_leg

    run = run_context()
    if run is None:
        print("  not a CI run: a check leg's row is put by CI only")
        return
    lines, why = put_leg(
        root,
        run,
        job=job,
        label=run.leg,
        trace=trace if trace.is_absolute() else root / trace,
    )
    for line in lines:
        print(line)
    if why:
        fail(
            f"the leg's row could not be put on its per-run ref ({why}): a leg"
            " whose write fails is red, since the gate job would judge it by"
            " what it never put"
        )


@ci.task(name="leg", hidden=True)
def ci_leg(
    *,
    job: Annotated[str, doc("the job's name as the forge lists it")] = "",
    trace: Annotated[Path, doc("the trace the gate wrote")] = Path(TRACE),
) -> None:
    """Put this check leg's row and the files its entries left on its ref, in one write.

    The check leg's last entry. The row is the leg's timing half, read
    from the trace the profiled gate wrote, with the scope the gate
    ran; beside it go the files the leg's other entries left in its
    spool, ``.workshop/leg/``, each under its own name. A trace that
    cannot be read prints its reason and the write goes on without
    the row. A write that fails is red.
    """
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    leg_flow(root, job=job, trace=trace)


def fold_flow(root: Path) -> None:
    """Fold each platform's shards on the run's artifacts into one leg."""
    from livery.git import remote_snapshot
    from livery.workshop._ci_context import is_main_push, run_context
    from livery.workshop._fold import fold_run

    run = run_context()
    if run is None:
        print("  not a CI run: a platform's shards are folded by CI only")
        return
    fetch = ("proved/trees",) if is_main_push(run) else ()
    with remote_snapshot(state_store(root), fetch=fetch):
        fold_run(root, run)


@ci.task(name="fold", hidden=True)
def ci_fold() -> None:
    """Fold each platform's shards into one check leg on the run's refs.

    Runs in the gate job before the judges, the collect, the verdict
    and the stamp read the run's refs. A platform whose check leg ran
    as several shards has one ref per shard; the fold proves the
    shards are one leg's work (one scope, one item set from one
    durations row, every item in exactly one shard, every shard the
    matrix produces present) and puts one ref under the platform
    leg's key, the timing sums added and every other file folded by
    the extension that leaves it, then drops the shards' refs. A
    platform whose shards disagree, or one of whose shards left no
    ref, is red naming the platform, the shards and what differs. A
    run with no sharded platform says so and changes nothing.
    """
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    fold_flow(root)


metrics = ci.group("metrics", help="The timing rows CI writes", hidden=True)


def metrics_collect_flow(
    root: Path,
    repo: Repository,
    *,
    verdict: str = "",
    trigger: str = "",
    current_job: str = "",
) -> None:
    """Collect the run's rows into the metrics series; print every line."""
    from livery.git import remote_snapshot
    from livery.workshop._ci_context import run_context
    from livery.workshop._lookups import LOOKUPS, publish
    from livery.workshop._metrics import collect

    run = run_context()
    if run is None:
        print("  not a CI run: the run's timing rows are collected by CI only")
        return
    now = datetime.now(UTC)
    today = LOOKUPS.series(now.strftime("%Y-%m-%d")).name
    with remote_snapshot(
        state_store(root), fetch=(f"run/{run.run_id}/", "metrics", today)
    ):
        for line in collect(
            root,
            repo,
            run,
            sha=git.head_sha(root),
            verdict=verdict,
            trigger=trigger,
            current_job=current_job,
        ):
            print(line)
        if recorded := publish(root, run, now=now):
            print(recorded)


@metrics.task(name="collect")
def ci_metrics_collect(
    *,
    verdict: Annotated[
        str, doc("explicit run verdict (green, red, unfinished); inferred when empty")
    ] = "",
    trigger: Annotated[
        str, doc("the CI trigger that started the run; inferred when empty")
    ] = "",
) -> None:
    """Join the legs' timing rows with the forge's times into the run's file.

    Runs in the gate job before its verdict, and again with
    ``--verdict=red`` when the gate job fails so red runs leave a row
    too. Reads the per-run refs the legs wrote, asks the forge for the
    run's jobs and their steps, and puts the run's file on the metrics
    series under its window. The per-run refs stay for
    `ci.metrics.drop`, the job's last entry, so a red verdict leaves
    them for the forge's re-run of the job, which runs without its
    legs. Fails open loudly: every reason is printed and the exit
    stays 0.
    """
    found = _try_resolved("metrics collect")
    if found is None:
        return
    repo, root = found
    import os as _os

    metrics_collect_flow(
        root,
        repo,
        verdict=verdict,
        trigger=trigger,
        current_job=_os.environ.get("GITHUB_JOB", "gate"),
    )


def drop_flow(root: Path, repo: Repository, *, trigger: str, job: str) -> None:
    """Drop the run's per-run refs once every half is in; print every line."""
    from livery.git import remote_snapshot
    from livery.workshop._ci_context import run_context
    from livery.workshop._metrics import drop_halves
    from livery.workshop._triggers import half_writers

    run = run_context()
    if run is None:
        print("  not a CI run: the run's per-run refs are dropped by CI only")
        return
    with remote_snapshot(state_store(root), fetch=(f"run/{run.run_id}/",)):
        for line in drop_halves(
            root,
            repo,
            run,
            sha=git.head_sha(root),
            job=job,
            writers=half_writers(root, trigger),
        ):
            print(line)


@metrics.task(name="drop")
def ci_metrics_drop(
    *,
    trigger: Annotated[str, doc("the trigger whose jobs put the run's halves")] = "",
    job: Annotated[str, doc("this job's name as the forge lists it")] = "",
) -> None:
    """Drop the run's per-run refs, once every job that put a half is green.

    The last entry of a job that collected the run's row, after its
    verdict: this job is green when it runs. The refs stay while
    another job that puts a half (a check leg, or a sibling job of a
    trigger with no gate job) has not completed green, or any completed
    job is red, so a re-run finds what the legs put and the last of a
    trigger's collecting jobs is the one that drops. Fails open loudly:
    every reason is printed and the exit stays 0.
    """
    found = _try_resolved("metrics drop")
    if found is None:
        return
    repo, root = found
    drop_flow(root, repo, trigger=trigger, job=job)


def record_flow(
    root: Path,
    repo: Repository,
    *,
    trigger: str,
    job: str,
    verdict: str = "",
) -> None:
    """Put this job's half from its box, collect the run's row, drop when last.

    Every line is printed and none is a verdict: the row is a record
    of what the job did, and a job with no gate job to judge it stays
    green whatever its record could not do. The three steps share one
    listing of the store, taken here: the put records its ref in it,
    so the collect and the drop after it see the half it just put.
    """
    from livery.footman.profile import as_trace, parent_box, swept
    from livery.git import remote_snapshot
    from livery.workshop._ci_context import run_context
    from livery.workshop._metrics import put_leg
    from livery.workshop._triggers import trace_file

    run = run_context()
    if run is None:
        print("  not a CI run: a job's row is put by CI only")
        return
    with remote_snapshot(state_store(root), fetch=(f"run/{run.run_id}/", "metrics")):
        # The job's box, where the entries before this one left their
        # fragments: this process was handed it, and runs profiled
        # itself, so the environment names its own, empty, box instead.
        box = parent_box()
        if box is None:
            print(
                "  no profile box in this job's environment; the job's half stays"
                " unwritten"
            )
        else:
            events, origin = swept(box)
            trace = root / trace_file("job row")
            trace.write_text(as_trace(events, origin=origin), encoding="utf-8")
            lines, why = put_leg(root, run, job=job, label=run.leg, trace=trace)
            for line in lines:
                print(line)
            if why:
                print(
                    f"  {job}: the half could not be put ({why}); the row goes"
                    " without it"
                )
        metrics_collect_flow(
            root,
            repo,
            verdict=verdict,
            trigger=trigger,
            current_job=job,
        )
        drop_flow(root, repo, trigger=trigger, job=job)


@metrics.task(name="record")
def ci_metrics_record(
    *,
    trigger: Annotated[str, doc("the trigger this job belongs to")] = "",
    job: Annotated[str, doc("this job's name as the forge lists it")] = "",
    verdict: Annotated[
        str, doc("explicit run verdict (green, red, unfinished); inferred when empty")
    ] = "",
) -> None:
    """Record this job's run: its half, the run's row, the refs dropped when last.

    The last entry of every job of a trigger with no gate job (scheduled,
    release, or a trigger a package contributes). The half is the union of
    the traces the job's entries left in its profile box, put on the job's
    per-run ref; the collect then writes the run's row from every half
    present, so each job's write carries the jobs before it; the drop takes
    the refs once every job of the trigger has completed green. Fails open
    loudly: every reason is printed and the exit stays 0.
    """
    found = _try_resolved("metrics record")
    if found is None:
        return
    repo, root = found
    record_flow(root, repo, trigger=trigger, job=job, verdict=verdict)


profile = ci.group("profile", help="A run as one timeline")


@profile.default
def ci_profile(
    *,
    run: Annotated[str, doc("the run's id; the newest for HEAD by default")] = "",
    from_: Annotated[
        str, doc("walk every run about this commit, and what its merge caused")
    ] = "",
    into: Annotated[str, doc("where the file lands; the contract's own by default")] = (
        ""
    ),
) -> None:
    """Write one CI run as one timeline, to open at ui.perfetto.dev.

    Every job of the run is a track at the forge's own times, its steps
    inside it, and each leg that kept a trace brings its own tasks, steps
    and tests, laid on the run's clock by the origin each side recorded.
    This is what the legs' traces are kept for, and what the window bounds.

    ``--from=<commit>`` writes the chain instead: every run about that
    commit, and the runs of the commit its merge produced. A release is
    two commits and one hop, so the pull request's run, the base's own
    run and the wave land in one file. Any commit-ish a checkout can
    resolve names it, ``HEAD`` included.

    Refuses when no file could be written, naming why: a person asked for
    one. A run whose traces have aged out of the window still assembles from
    the forge's skeleton alone, and says which legs brought nothing.
    """
    from livery.workshop._traces import write_chain, write_run

    repo, root = _resolved()
    where = Path(into) if into else None
    if from_:
        commit = git.sha_of(root, from_)
        if not commit:
            fail(f"--from={from_} names no commit this checkout can resolve")
        path, lines = write_chain(root, repo, commit, into=where)
        for line in lines:
            print(f"  {line}")
        if path is None:
            fail(lines[0] if lines else f"nothing about {commit[:12]}")
        print(f"  profile: {path}")
        return
    path, lines = write_run(
        root,
        repo,
        run_id=run,
        head_sha="" if run else git.head_sha(root),
        into=where,
    )
    for line in lines:
        print(f"  {line}")
    if path is None:
        fail(lines[0] if lines else "no run to assemble")
    print(f"  profile: {path}")


def timings_flow(root: Path, *, since: int, base: int) -> None:
    """Print the rendered timings."""
    from livery.git import remote_snapshot
    from livery.workshop._metrics import render

    with remote_snapshot(state_store(root), fetch=("metrics",)):
        for line in render(root, since=since, base=base):
            print(line)


@ci.task(name="timings", effect="query")
def ci_timings(
    since: Annotated[int, doc("the recent runs the movers judge")] = 1,
    base: Annotated[int, doc("the runs before them the movers compare against")] = 20,
) -> None:
    """Print the CI timings: per job and metric the latest, p50, p90, and the movers.

    Reads the metrics series the gate job writes; CI is its only
    writer, a local run reads. Per job, every metric's latest value
    and its median and ninetieth percentile over the series' window;
    a platform that ran as shards is one job, its folded row, with a
    line per shard under it giving the shard's wall and queue times
    from the newest run. Then the biggest movers: the recent runs'
    median against the base runs' median. Then the speed marks, each
    package's mark on each leg beside the newest run's time.
    """
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    timings_flow(root, since=since, base=base)


def balance_flow(root: Path, *, cap: int, write: bool) -> None:
    """Print the balancer's window, tables, and proposals; *write* applies them."""
    from livery.git import remote_snapshot
    from livery.workshop import _balance

    with remote_snapshot(
        state_store(root), fetch=("metrics", "measures", "durations/")
    ):
        balance = _balance.read(root, cap=cap)
    for line in balance.lines:
        print(line)
    proposals = _balance.collect_proposals(root, balance)
    for line in _balance.proposal_lines(proposals):
        print(line)
    if write:
        if not proposals:
            print(f"  {_balance.judge(balance).why}")
            return
        for item in proposals:
            item.apply(root)
        if any(item.needs_sync for item in proposals):
            print(
                f"  run `{footman.prog()} sync` to render the workflows with the counts"
            )


@ci.task(name="balance", effect="query")
def ci_balance(
    max_: Annotated[
        int,
        doc(
            "the largest shard count a platform may take; 0 reads [ci] shards-max,"
            " 4 when the contract is silent"
        ),
    ] = 0,
    write: Annotated[bool, doc("rewrite [ci] shards when due")] = False,
    submit: Annotated[
        bool,
        doc(
            "write, commit on the day's branch and open its pull request, unarmed"
            " (implies --write)"
        ),
    ] = False,
) -> None:
    """Predict each check platform's wall at one to several shards; propose the counts.

    Reads the metrics series the gate job writes; CI is its only
    writer, a local run reads. Per platform, a runner and a Python,
    the newest ten rows whose check jobs ran the full gate and
    succeeded give the medians of four measures: F, the setup and
    teardown the forge timed around the call; O, the summed wall of
    the gate steps that are not test steps, which the first shard
    alone runs; S, the summed test time over every package; and p,
    the parallelism the test step reached, S over its wall. The
    shards of a platform fold into one reading. The first shard's
    slice is lighter by the tests O holds back, so the wall at n
    shards is predicted as F + max(O, (S / p + O) / n) and the runner
    seconds as about n F + S / p + O; the table prints
    both for every count up to the cap, ``[ci] shards-max`` or
    ``--max`` under it.

    The proposal: the slowest platform, the largest wall at one
    shard, takes the largest count whose every added shard saved at
    least F; every other platform takes the smallest count whose
    wall is within 15% of the slowest platform's, or the cap, named.
    The proposal prints as the TOML ``[ci] shards`` would hold, with the predicted
    wall of the slowest leg beside its wall at one shard. A platform
    with fewer than three such rows keeps its count and is named. A
    store that cannot be read prints why and proposes nothing.

    Without a flag the verb changes nothing. ``--write`` rewrites ``[ci] shards``
    in the root ``workshop.toml`` when a count differs from
    the contract's and the predicted wall at the proposed counts
    differs from the wall at the contract's counts by more than 10%,
    so a count does not move back and forth; every comment and every
    other key stay, a count of one is left out of a table, a table
    that would be empty is removed, and ``[ci] shards-max`` is read
    and never written. It prints what each key becomes, or why nothing
    was written: no platform with enough rows, no count changed, or a
    wall that moved less. The workflows follow at the next ``fm sync``,
    which the last line says. ``--submit`` writes the same change on
    the day's branch, ``chore/balance-<date>``, renders the workflows,
    commits it as ``chore(ci): the check legs run as <counts>`` and
    submits it unarmed, for a person to merge; it runs from origin's
    default branch alone and says so otherwise, and a day whose branch
    origin already holds at these counts submits nothing and says so.
    The scheduled runs it once a day. A count can also be set by hand.
    """
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if submit:
        from livery.workshop import _balance

        _balance.submit(root, cap=max_)
        return
    balance_flow(root, cap=max_, write=write)


def _github_public(root: Path, repo: Repository) -> tuple[bool, str]:
    """Whether *repo* is a public repository on GitHub, and why that is unknown.

    False with no reason on another forge, or when GitHub says the
    repository is private. False with the reason when GitHub did not
    answer, or knows no such repository: the caller prints it, so a
    missing price is never silent on the one forge that prices.
    """
    from livery.workshop._forge_lane import forge_kind, this_forge

    if forge_kind(root) != "github":
        return False, ""
    try:
        info = this_forge(root).get_repo(repo.owner, repo.name)
    except ForgeError as error:
        return False, (
            f"GitHub did not say whether {repo.owner}/{repo.name} is public: {error}"
        )
    if info is None:
        return False, f"GitHub knows no repository {repo.owner}/{repo.name}"
    return not info.private, ""


def usage_flow(root: Path, repo: Repository, *, since: int) -> None:
    """Print the window's runner-minutes by runner label; price them where GitHub would.

    Fails when the window holds no row, naming what writes one.
    """
    from livery.git import remote_snapshot
    from livery.workshop._metrics import SERIES, read_tail_window
    from livery.workshop._usage import default_runner, price, render, usage

    if since < 0:
        fail(f"--since={since} names no count of runs: 0 reads the whole window")
    with remote_snapshot(state_store(root), fetch=("metrics",)):
        found = (
            read_tail_window(
                state_store(root),
                batch_sizes=(since, since),
                series=SERIES,
                done=lambda seen: len(seen) >= since,
                fall_back_to_all=False,
            )
            if since > 0
            else SERIES.rows(state_store(root))
        )
    if found.failed:
        fail(found.reason)
    for skipped in found.skipped:
        print(f"  {skipped}")
    entries = [row.data for row in found.rows[: since or None]]
    if not entries:
        fail(
            "the metrics window is empty: the gate job of a run on the forge"
            " writes one row per run; nothing to sum"
        )
    runner = default_runner(root)
    summed = usage(entries, default_runner=runner)
    for line in render(summed, default_runner=runner):
        print(line)
    public, why = _github_public(root, repo)
    if why:
        print(f"  not priced: {why}")
    elif public:
        for line in price(summed):
            print(line)


@ci.task(name="usage", effect="query")
def ci_usage(
    since: Annotated[int, doc("the newest runs read; 0 reads the whole window")] = 0,
) -> None:
    """Sum the window's runner-minutes by runner label; price them where GitHub would.

    Reads the metrics series the gate job writes; CI is its only
    writer, a local run reads. Every job of every run in the window,
    or of the newest ``--since`` runs, is counted on one runner label:
    a check leg on the runner its job name lists, every other job (the
    gate job, the docs build, the release jobs) on the first runner
    ``[ci] runners`` names, where the workflow places them. Per label
    and kind the jobs and the minutes, then the total and the minutes
    per 30 days from the window's span. A job without a wall time,
    still running when the gate job collected or never started, is
    counted apart and priced as nothing.

    On GitHub, when the repository is public, the same minutes are
    priced at GitHub's rates for the standard runners of a private
    repository, by the class the label names (linux, windows, macos),
    with the total, the USD per 30 days and the source page: a public
    repository is not billed for them, and the price says what the
    matrix would cost one that is. On another forge, or on a private
    GitHub repository, nothing is priced.

    Fails when the window holds no row: the gate job of a run on the
    forge writes one.
    """
    repo, root = _resolved()
    usage_flow(root, repo, since=since)


def _flaky_data(
    root: Path,
    *,
    include_all: bool = False,
    leg: str = "",
    store: git.StateStore | None = None,
) -> tuple[list[str], list[dict[str, object]]]:
    """Compute both human output lines and structured records for ``ci.flaky``."""
    from livery.workshop._proved import collect_flaky_records

    all_records, why = collect_flaky_records(root, leg=leg, store=store)
    if why:
        fail(why)
    active_records = [rec for rec in all_records if rec.active]
    resolved_count = len(all_records) - len(active_records)
    selected = list(all_records) if include_all else active_records
    payload = [rec.to_dict() for rec in selected]

    qualifier = f" ({leg})" if leg else ""
    if not selected:
        if include_all:
            return [f"  no flaky tests recorded{qualifier}"], payload
        suffix = (
            f" ({resolved_count} resolved; pass --all to list)"
            if resolved_count
            else ""
        )
        return [f"  no active flaky tests{qualifier}{suffix}"], payload

    if include_all:
        header = (
            f"  flaky{qualifier}: {len(selected)} record(s)"
            f" ({len(active_records)} active, {resolved_count} resolved)"
        )
    else:
        resolved_note = (
            f" ({resolved_count} resolved; pass --all to list)"
            if resolved_count
            else ""
        )
        header = (
            f"  flaky{qualifier}: {len(selected)} active flaky test(s){resolved_note}"
        )

    lines = [header]
    for rec in selected:
        detail = f" ({rec.reason})" if rec.status == "resolved" and rec.reason else ""
        lines.append(
            f"  {rec.unit}  [{rec.leg}]  green={rec.green} red={rec.red}"
            f"  {rec.status}{detail}  {rec.last_seen or '(unstamped)'}"
        )
    return lines, payload


def flaky_flow(
    root: Path,
    *,
    include_all: bool = False,
    leg: str = "",
    as_json: bool = False,
    store: git.StateStore | None = None,
) -> list[str]:
    """Return formatted lines for ``fm ci.flaky``."""
    import json as _json

    lines, payload = _flaky_data(root, include_all=include_all, leg=leg, store=store)
    if as_json:
        return [_json.dumps(payload, indent=1, sort_keys=True)]
    return lines


@ci.task(name="flaky", effect="query")
def ci_flaky(
    all_: Annotated[
        bool, doc("include historical resolved flakes whose fingerprint moved")
    ] = False,
    leg: Annotated[str, doc("filter to one platform leg")] = "",
) -> list[dict[str, object]]:
    """List flaky tests recorded in the proved store.

    Aggregates ``green`` and ``red`` verdict counts across loaded ``proved``
    refs per ``(leg, unit, fingerprint)`` so a test green on ``main`` and red
    on a branch at the same fingerprint surfaces as flaky. By default lists
    only active flakes whose recorded read-set or unit fingerprint still
    matches the current checkout on disk; fixing a flaky test moves its
    fingerprint and clears it automatically. Pass ``--all`` to include
    historical resolved flakes still inside the proved window. Pass global
    ``fm --json ci.flaky`` to read the structured payload in ``returned``.
    """
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    lines, payload = _flaky_data(root, include_all=all_, leg=leg)
    for line in lines:
        print(line)
    return payload


@ci.task(name="lookups", effect="query")
def ci_lookups(
    days: Annotated[int, doc("how many days of runs to read")] = 7,
    top: Annotated[
        int, doc("how many changed inputs and avoidable units to name; 0 names none")
    ] = 10,
) -> dict[str, object]:
    """Say which stored test results CI runs found, and why the others were missing.

    Reads the lookups every gate job records for 30 days. A miss is new
    (the unit was never measured), changed (never with these inputs),
    expired (the result was stored and dropped), in progress (another run
    was measuring it), elsewhere (only a branch the run does not read had
    it), failed before, unusable, forced (a full run asks for nothing), or
    not stored. For the changed ones the report names the inputs that made
    the most seconds run. The last lines replay the log: for each keeping time, the
    hits it would lose and the expired results it would keep. Pass global
    ``fm --json ci.lookups`` to read the numbers in ``returned``.
    """
    from livery.workshop._lookups import read_runs, report

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    runs, why = read_runs(state_store(root), days=days, now=datetime.now(UTC))
    if why:
        fail(f"the lookups could not be read ({why}); check the remote and retry")
    lines, data = report(runs, top=top)
    for line in lines:
        print(line)
    return data


@ci.task(name="narrowing", effect="query")
def ci_narrowing(
    leg: Annotated[
        str, doc("main leg to inspect; defaults to the Linux check leg")
    ] = "",
    top: Annotated[int, doc("maximum entries per section (0 for all)")] = 20,
    undeclared: Annotated[
        bool, doc("only show reads outside declared package dependency closures")
    ] = False,
    diff: Annotated[
        bool, doc("explain which tests the current branch diff would select")
    ] = False,
    base: Annotated[str, doc("base branch for --diff")] = "main",
    replay: Annotated[
        int,
        doc(
            "replay the last N first-parent commits to rank change_rate * blast_radius"
            " hotspots and compare package-grain vs piece/footprint-grain selectivity"
        ),
    ] = 0,
) -> dict[str, object]:
    """Inspect test-narrowing blast radius, undeclared coupling, and diff selection.

    Reads per-item read-sets from ``proved/main/<leg>`` and item durations
    from ``durations/<leg>`` (falling back cleanly to the offline mirror when
    origin is unreachable). Prints a summary, the top blast-radius files and
    directories ranked by invalidated items and seconds, and the widest tests
    by out-of-closure reads. ``--undeclared`` focuses purely on accidental
    reads outside declared ``[[depends]]`` closures; ``--diff`` explains
    which recorded test items the current branch's changes against ``--base``
    would trigger; ``--replay=<commits>`` replays the last N first-parent
    commits to rank ``change_rate * blast_radius`` hotspots and compare
    package-grain vs footprint-grain vs piece-grain selectivity. Pass global
    ``fm --json ci.narrowing`` to read the structured payload in ``returned``.
    """
    from livery.workshop._narrowing_report import narrowing_data

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    lines, payload, why = narrowing_data(
        root,
        leg=leg,
        top=top,
        undeclared=undeclared,
        diff=diff,
        base=base,
        replay=replay,
    )
    if why:
        fail(why)
    for line in lines:
        print(line)
    return payload if payload is not None else {}


def degrade_flow(
    repo: Repository,
    root: Path,
    *,
    skip: str = "",
    duration: str = "4h",
    clear: bool = False,
    status: bool = False,
    as_json: bool = False,
    now: object = None,
) -> dict[str, object]:
    """Manage the time-bounded ``LIVERY_SKIP_RUNNERS`` CI outage valve.

    ``--skip=<runner>`` validates that every named runner is listed in
    ``[ci] runners`` and that at least one runner remains active, parses
    *duration* (capped at 24h), merges with any non-expired existing entries,
    and stores ``LIVERY_SKIP_RUNNERS`` via ``repo.variables.set``.
    ``--clear`` deletes ``LIVERY_SKIP_RUNNERS``. ``--status`` (or no action
    flags) reads ``LIVERY_SKIP_RUNNERS`` and reports active bypasses and
    remaining TTL.
    """
    import json as _json
    from datetime import UTC, datetime

    from livery.workshop._degrade import (
        SKIP_RUNNERS_VAR,
        DegradedRunner,
        configured_runners,
        format_degraded_runners,
        format_duration,
        parse_degraded_runners,
        parse_duration,
    )

    if clear and skip:
        fail("pass either --skip or --clear, not both")
    if clear and status:
        fail("pass either --clear or --status, not both")
    if skip and status:
        fail("pass either --skip or --status, not both")

    current = now if isinstance(now, datetime) else datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    else:
        current = current.astimezone(UTC)

    def _entry_dict(entry: DegradedRunner) -> dict[str, object]:
        return {
            "runner": entry.runner,
            "expires_at": entry.format_expiry(),
            "remaining_seconds": int(entry.remaining(now=current).total_seconds()),
        }

    if clear:
        had_degraded = False
        try:
            had_degraded = bool((repo.variables.get(SKIP_RUNNERS_VAR) or "").strip())
        except (ForgeError, Unsupported, OSError):
            had_degraded = False
        try:
            repo.variables.delete(SKIP_RUNNERS_VAR)
        except ForgeError as exc:
            fail(f"could not clear {SKIP_RUNNERS_VAR}: {exc}")
        reprove_note = _reprove_main_after_degrade(repo, root) if had_degraded else ""
        clear_payload: dict[str, object] = {
            "variable": SKIP_RUNNERS_VAR,
            "cleared": True,
            "degraded": [],
        }
        if as_json:
            print(_json.dumps(clear_payload))
        else:
            print(f"  cleared {SKIP_RUNNERS_VAR} (no runners degraded)")
            if reprove_note:
                print(f"  {reprove_note}")
        return clear_payload

    if skip:
        requested = list(
            dict.fromkeys(piece.strip() for piece in skip.split(",") if piece.strip())
        )
        if not requested:
            fail("--skip requires at least one runner label")
        try:
            delta = parse_duration(duration)
        except ValueError as exc:
            fail(str(exc))
        configured = configured_runners(root)
        unknown = [runner for runner in requested if runner not in configured]
        if unknown:
            fail(
                f"unknown runner(s): {', '.join(unknown)};"
                f" [ci] runners lists {', '.join(configured)}"
            )
        try:
            existing_raw = repo.variables.get(SKIP_RUNNERS_VAR)
        except ForgeError as exc:
            fail(f"could not read {SKIP_RUNNERS_VAR}: {exc}")
        existing_entries = parse_degraded_runners(
            existing_raw or "", now=current, warn=lambda _msg: None
        )
        expires_at = (current + delta).replace(microsecond=0)
        merged_by_name: dict[str, DegradedRunner] = {
            entry.runner: entry
            for entry in existing_entries
            if entry.runner in configured
        }
        for runner in requested:
            merged_by_name[runner] = DegradedRunner(
                runner=runner, expires_at=expires_at
            )
        remaining = [runner for runner in configured if runner not in merged_by_name]
        if not remaining:
            fail(
                f"refused: cannot degrade all [ci] runners"
                f" ({', '.join(configured)}); at least one runner must remain active"
            )
        merged = tuple(merged_by_name[name] for name in sorted(merged_by_name))
        encoded = format_degraded_runners(merged)
        try:
            repo.variables.set(SKIP_RUNNERS_VAR, encoded)
        except ForgeError as exc:
            fail(f"could not set {SKIP_RUNNERS_VAR}: {exc}")
        skip_payload: dict[str, object] = {
            "variable": SKIP_RUNNERS_VAR,
            "value": encoded,
            "degraded": [_entry_dict(entry) for entry in merged],
        }
        if as_json:
            print(_json.dumps(skip_payload))
        else:
            for entry in merged:
                rem = format_duration(entry.remaining(now=current))
                print(
                    f"  DEGRADED: skipping {entry.runner} until"
                    f" {entry.format_expiry()} ({rem} remaining)"
                )
            print(f"  set {SKIP_RUNNERS_VAR}={encoded}")
        return skip_payload

    # Status mode (explicit --status or invoked with no action flags).
    try:
        raw = repo.variables.get(SKIP_RUNNERS_VAR)
    except ForgeError as exc:
        fail(f"could not read {SKIP_RUNNERS_VAR}: {exc}")
    active = parse_degraded_runners(raw or "", now=current)
    status_payload: dict[str, object] = {
        "variable": SKIP_RUNNERS_VAR,
        "degraded": [_entry_dict(entry) for entry in active],
    }
    if as_json:
        print(_json.dumps(status_payload))
        return status_payload
    if not active:
        print("  no runners degraded")
        return status_payload
    for entry in active:
        rem = format_duration(entry.remaining(now=current))
        print(
            f"  DEGRADED: skipping {entry.runner} until"
            f" {entry.format_expiry()} ({rem} remaining)"
        )
    return status_payload


@ci.task(name="degrade")
def ci_degrade(
    skip: Annotated[
        str,
        doc("runner label(s) to bypass on pull requests, comma-separated"),
    ] = "",
    for_: Annotated[
        str,
        doc("TTL duration for the bypass (e.g. 30m, 4h, 1d; max 24h)"),
    ] = "4h",
    clear: Annotated[
        bool,
        doc("clear all degraded runner bypasses (delete LIVERY_SKIP_RUNNERS)"),
    ] = False,
    status: Annotated[
        bool,
        doc("show active degraded runners and remaining TTL"),
    ] = False,
) -> dict[str, object]:
    """Temporarily bypass an outaged CI runner platform with automatic TTL expiry.

    Stores a time-bounded ``LIVERY_SKIP_RUNNERS`` repository CI variable on the
    forge (``<runner>@<iso-utc-expiry>``, capped at 24h) so pull requests keep
    merging during a hosted runner outage with zero commits. Scheduled audits
    and manual ``workflow_dispatch`` runs ignore degraded mode. At least one
    runner from ``[ci] runners`` always remains active. Pass global
    ``fm --json ci.degrade`` to read the structured payload in ``returned``.
    """
    if skip or clear:
        repo, root = _resolved_admin()
    else:
        repo, root = _resolved()
    return degrade_flow(
        repo,
        root,
        skip=skip,
        duration=for_,
        clear=clear,
        status=status,
    )


cache = ci.group("cache", help="CI cache preparation", hidden=True)


def prune_uv_cache_editables(
    cache_dir: Path,
    *,
    run_prune: Callable[[Path], None] | None = None,
) -> tuple[int, int]:
    """Prune workspace editable builds from *cache_dir* while keeping PyPI wheels.

    Removes ``sdists-v*/editable`` and ``builds-v*`` entries (which belong to
    local workspace editable builds and ephemeral build environments) and runs
    plain ``uv cache prune`` (never ``--ci``) so orphaned ``archive-v*``
    entries from removed editables are reclaimed while prebuilt PyPI wheels
    stay intact.

    Args:
        cache_dir: Path to ``UV_CACHE_DIR``.
        run_prune: Optional callback invoked with *cache_dir* instead of
            spawning ``uv cache prune`` (for deterministic unit tests).

    Returns:
        ``(editable_removed, build_removed)`` directory counts removed before
        ``uv cache prune``.
    """
    import os
    import shutil

    if not cache_dir.is_dir():
        return 0, 0
    editable_removed = 0
    for bucket in sorted(cache_dir.glob("sdists-v*")):
        editable = bucket / "editable"
        if editable.is_dir():
            editable_removed += sum(1 for _ in editable.iterdir())
            shutil.rmtree(editable, ignore_errors=True)
    build_removed = 0
    for bucket in sorted(cache_dir.glob("builds-v*")):
        if bucket.is_dir():
            build_removed += sum(1 for _ in bucket.iterdir())
            shutil.rmtree(bucket, ignore_errors=True)
    if run_prune is not None:
        run_prune(cache_dir)
    else:
        import livery.tools as tools

        tools.uv.opts(
            nofail=True,
            recorded=False,
            env={**os.environ, "UV_CACHE_DIR": str(cache_dir)},
        )("cache", "prune")
    return editable_removed, build_removed


@cache.task(name="prepare")
def ci_cache_prepare(
    uv_cache: Annotated[
        str, doc("path to UV_CACHE_DIR to prune workspace editable builds from")
    ] = "",
    sweep_tools: Annotated[
        bool, doc("sweep unreached strongroom objects from the tool store")
    ] = True,
) -> None:
    """Prepare CI caches before ``actions/cache/save`` uploads them on ``main``.

    Sweeps unreached objects from the machine's toolroom strongroom store
    (when present) and removes workspace editable builds from ``UV_CACHE_DIR``
    without running ``uv cache prune --ci``, keeping prebuilt PyPI wheels.
    """
    if sweep_tools:
        from livery.workshop._tools import store_home

        home = store_home()
        if (home.store / "strongroom.cbor").is_file():
            removed, error = home.sweep()
            if error:
                print(f"  toolroom sweep skipped ({error})")
            else:
                print(f"  toolroom sweep: {removed} unreached object(s) removed")
    overrides = {"uv": uv_cache.strip()} if uv_cache.strip() else None
    for cache_note in prepare_extension_caches(
        workspace_root(),
        ephemeral_only=False,
        include_uv=True,
        overrides=overrides,
    ):
        print(f"  {cache_note}")
