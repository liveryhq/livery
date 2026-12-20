"""The CI run this process belongs to, and the state store built with its policy.

The run context reads the runner's environment: GitHub's and Gitea's
``GITHUB_*`` variables, GitLab's ``CI_*``. [livery.workshop.state_store][]
builds the [livery.git.StateStore][] every verb reads and writes the
workshop's series through, with the three answers the store takes as
construction data: whether this is a CI run, the identity every commit
carries, and the variable a published listing travels in.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.footman as footman
from livery import git
from livery.workshop._roots import LEG_VARIABLE as LEG_VARIABLE
from livery.workshop._roots import TRIGGER_VARIABLE as TRIGGER_VARIABLE

if TYPE_CHECKING:
    from livery.workshop._shard import Shard

#: The variable a published snapshot's file is named in: the job
#: runner takes one listing for the whole job and every entry it
#: spawns reads through it instead of listing again.
SNAPSHOT_VARIABLE = "WORKSHOP_SNAPSHOT"


def state_store(root: Path) -> git.StateStore:
    """Open the state store of the checkout at *root*, with the workshop's policy.

    A CI run may write a ``ci_only`` series and a desk may not; every
    commit the store makes is by the tools' identity
    ([livery.git.tool_identity][]); a published listing travels in the
    ``WORKSHOP_SNAPSHOT`` variable. Every series the workshop and its
    extensions keep is read and written through it.
    """
    prog = footman.prog()
    return git.StateStore(
        root,
        in_ci=run_context() is not None,
        identity=git.tool_identity(prog),
        snapshot_variable=SNAPSHOT_VARIABLE,
        prog=prog,
    )


@dataclass(frozen=True)
class RunContext:
    """The CI run this process belongs to, as the runner's environment names it.

    Attributes:
        forge: ``github``, ``gitea``, or ``gitlab``.
        run_id: The forge's identifier of the run (GitLab: the pipeline).
        event: What started the run (``push``, ``pull_request``, ...).
        ref: The ref the run is for, as the runner spells it.
        head_sha: The commit the forge files the run under. On a pull
            request the checkout is the merge commit the forge
            synthesised, and the run's own head is the pull request's
            head, which the event payload names; on a push both are
            the same commit. Empty when the runner did not say.
        base_ref: The branch a pull request proposes into, as the event
            payload names it (GitLab: the merge request's target);
            empty on a push or when the runner did not say.
        leg: The check leg this process runs in (``check-ubuntu-latest-3.14``),
            as the job runner names it in ``WORKSHOP_LEG`` for every entry it
            spawns; empty outside a scheduled job.
        head_ref: The branch a pull request comes from, as the event
            payload names it (GitLab: the merge request's source), the
            base of the branch's own coverage record; empty on a push
            or when the runner did not say.
        labels: The pull request's label names, as the event payload
            names them (GitLab: ``CI_MERGE_REQUEST_LABELS``); empty on
            a push, on a payload that does not name them, or when the
            runner did not say.
        attempt: Which attempt of the run this is, as the runner
            counts them from 1 (GitHub's and Gitea's
            ``GITHUB_RUN_ATTEMPT``); a rerun of some or all jobs is the
            next attempt. Empty on GitLab, and when the runner did not
            say. A shard records it, so the gate job's fold can tell
            shards of two attempts apart.
        pull_request: The pull request (or merge request) number from
            the event payload; ``None`` on a push, schedule, or dispatch.
        is_fork_pr: Whether this pull request (or merge request) comes
            from a fork repository whose token is read-only against
            upstream ``origin``.
    """

    forge: str
    run_id: str
    event: str
    ref: str
    head_sha: str = ""
    base_ref: str = ""
    leg: str = ""
    head_ref: str = ""
    labels: tuple[str, ...] = ()
    attempt: str = ""
    pull_request: int | None = None
    is_fork_pr: bool = False

    @property
    def shard(self) -> Shard:
        """The shard the leg runs as, read from the end of `leg`; one of one without.

        ``check-windows-latest-3.14-2of4`` runs as the second of four
        shards; ``check-ubuntu-latest-3.14``, and an empty leg, as the
        one shard of one. The label is the only source, so the shard
        and the leg cannot disagree. A [livery.workshop.Shard][].

        Raises:
            ValueError: When the label ends in a shard spelling outside
                the form, such as ``0of2``, naming it.
        """
        # Imported here: the shard module opens the state store through
        # this one, so a module-level import would be a cycle.
        from livery.workshop._shard import shard_of

        return shard_of(self.leg)


def event_payload(environ: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """The runner's event payload, or ``None`` when there is none to read.

    GitHub and Gitea write the event that started the run to the file
    ``GITHUB_EVENT_PATH`` names; a payload that is missing or does not
    parse reads as none, so a caller falls back rather than fails.
    GitLab writes no file and carries the same facts as variables, so a
    merge request pipeline answers with the payload's ``pull_request``
    shape built from ``CI_MERGE_REQUEST_*``: the iid as the number, the
    title, the source branch and head sha, and the target branch. Any
    other GitLab pipeline has no payload.
    """
    env = os.environ if environ is None else environ
    path = env.get("GITHUB_EVENT_PATH", "")
    if not path:
        if env.get("GITLAB_CI") == "true" and (
            env.get("CI_MERGE_REQUEST_IID") or env.get("WORKSHOP_PARENT_MR_IID")
        ):
            mr_iid = env.get("CI_MERGE_REQUEST_IID") or env.get(
                "WORKSHOP_PARENT_MR_IID", ""
            )
            return {
                "pull_request": {
                    "number": int(mr_iid),
                    "title": env.get("CI_MERGE_REQUEST_TITLE", ""),
                    "head": {
                        "ref": env.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", "")
                        or env.get("WORKSHOP_PARENT_MR_SOURCE_BRANCH", ""),
                        "sha": env.get("CI_COMMIT_SHA", ""),
                    },
                    "base": {
                        "ref": env.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "")
                        or env.get("WORKSHOP_PARENT_MR_TARGET_BRANCH", "")
                    },
                }
            }
        return None
    try:
        payload = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def dispatch_inputs(
    names: tuple[str, ...], environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The dispatch inputs *names*, as the run received them; ``""`` for one it did not.

    GitHub and Gitea carry a dispatch's inputs in the event payload
    under ``inputs``; GitLab carries them as pipeline variables, which
    arrive as environment variables named by the input. A run that no
    dispatch started, or a process outside CI, has none, and every
    name reads empty.
    """
    env = os.environ if environ is None else environ
    payload = event_payload(env)
    carried = (payload or {}).get("inputs") or {}
    found: dict[str, str] = {}
    for name in names:
        if isinstance(carried, dict) and carried.get(name) not in (None, ""):
            found[name] = str(carried[name])
        else:
            found[name] = env.get(name, "")
    return found


def _event_head_sha(env: Mapping[str, str]) -> str:
    """The pull request's head from the event payload, or the pushed commit.

    A payload that is missing or does not parse falls back to the
    pushed commit: the lookup then works on a push and misses on a
    pull request, which the collect names rather than fails on.
    """
    payload = event_payload(env)
    if payload is not None:
        head = (payload.get("pull_request") or {}).get("head") or {}
        if isinstance(head, dict) and head.get("sha"):
            return str(head["sha"])
    return env.get("GITHUB_SHA", "")


def _event_base_ref(env: Mapping[str, str]) -> str:
    """The pull request's base branch from the event payload, or empty."""
    payload = event_payload(env)
    if payload is None:
        return ""
    base = (payload.get("pull_request") or {}).get("base") or {}
    if isinstance(base, dict) and base.get("ref"):
        return str(base["ref"])
    return ""


def _event_head_ref(env: Mapping[str, str]) -> str:
    """The pull request's source branch: the payload's, else the runner's variable."""
    payload = event_payload(env)
    if payload is not None:
        head = (payload.get("pull_request") or {}).get("head") or {}
        if isinstance(head, dict) and head.get("ref"):
            return str(head["ref"])
    return env.get("GITHUB_HEAD_REF", "")


def _event_pull_request(env: Mapping[str, str]) -> int | None:
    """The pull request number from the event payload or GitLab MR vars, or ``None``."""
    payload = event_payload(env) or {}
    number = (payload.get("pull_request") or {}).get("number")
    if isinstance(number, int) and not isinstance(number, bool):
        return number
    if isinstance(number, str) and number.isdigit():
        return int(number)
    for key in ("CI_MERGE_REQUEST_IID", "WORKSHOP_PARENT_MR_IID"):
        raw = env.get(key, "").strip()
        if raw.isdigit():
            return int(raw)
    return None


def _event_labels(env: Mapping[str, str]) -> tuple[str, ...]:
    """The pull request's label names: the payload's, else GitLab's variable.

    GitHub and Gitea write each label as an object under
    ``pull_request.labels``; GitLab carries the names comma-joined in
    ``CI_MERGE_REQUEST_LABELS``. A payload that is missing, does not
    parse, or names no labels reads as none, so a caller treats the
    run as unlabelled rather than fails.
    """
    payload = event_payload(env) or {}
    raw = (payload.get("pull_request") or {}).get("labels")
    if isinstance(raw, list):
        return tuple(
            str(label["name"])
            for label in raw
            if isinstance(label, dict) and label.get("name")
        )
    joined = env.get("CI_MERGE_REQUEST_LABELS", "") or env.get(
        "WORKSHOP_PARENT_MR_LABELS", ""
    )
    return tuple(name.strip() for name in joined.split(",") if name.strip())


def _event_is_fork_pr(env: Mapping[str, str], *, forge: str, event: str) -> bool:
    """Whether *env* describes a pull/merge request from a fork repository.

    GitHub and Gitea expose ``pull_request.head.repo.full_name`` and
    ``pull_request.base.repo.full_name`` in ``GITHUB_EVENT_PATH``; a
    deleted/null ``head.repo`` (when ``repo`` is present in ``head`` or
    ``base``) is treated as a fork (safe read-only default). GitLab
    exposes ``CI_MERGE_REQUEST_SOURCE_PROJECT_PATH`` and
    ``CI_PROJECT_PATH``.
    """
    if event != "pull_request":
        return False
    if forge == "gitlab":
        parent_fork = env.get("WORKSHOP_PARENT_IS_FORK_MR", "").strip().lower()
        if parent_fork in ("1", "true", "yes"):
            return True
        if parent_fork in ("0", "false", "no"):
            return False
        target_key = (
            "CI_MERGE_REQUEST_PROJECT_PATH"
            if "CI_MERGE_REQUEST_PROJECT_PATH" in env
            else "CI_PROJECT_PATH"
        )
        if "CI_MERGE_REQUEST_SOURCE_PROJECT_PATH" in env or target_key in env:
            source_path = (
                env.get("CI_MERGE_REQUEST_SOURCE_PROJECT_PATH", "").strip().lower()
            )
            target_path = env.get(target_key, "").strip().lower()
            if not source_path or not target_path:
                return True
            return source_path != target_path
        return False
    payload = event_payload(env) or {}
    pr = payload.get("pull_request")
    if not isinstance(pr, dict):
        return False
    head = pr.get("head")
    base = pr.get("base")
    if not isinstance(head, dict) or not isinstance(base, dict):
        return False
    if "repo" not in head and "repo" not in base:
        return False
    head_repo = head.get("repo")
    base_repo = base.get("repo")
    if not isinstance(head_repo, dict) or not isinstance(base_repo, dict):
        return True
    head_name = str(head_repo.get("full_name") or "").strip().lower()
    base_name = str(base_repo.get("full_name") or "").strip().lower()
    if not head_name or not base_name:
        return True
    return head_name != base_name


#: GitLab's pipeline sources in the one event vocabulary the verbs
#: read: a merge request pipeline is a pull request run, and an API-,
#: trigger- or web-created pipeline is a dispatch, as the forge
#: backend maps a listed pipeline. A source not named here (``push``,
#: ``schedule``) is already the vocabulary's word.
GITLAB_EVENTS = {
    "merge_request_event": "pull_request",
    "api": "workflow_dispatch",
    "trigger": "workflow_dispatch",
    "web": "workflow_dispatch",
}


def run_context(environ: dict[str, str] | None = None) -> RunContext | None:
    """The CI run this process runs in, or ``None`` outside CI.

    GitHub and Gitea both speak the ``GITHUB_*`` variables (the
    act_runner keeps GitHub's names and adds ``GITEA_ACTIONS``);
    GitLab speaks ``GITLAB_CI`` and ``CI_*``, and its pipeline source
    is read through `GITLAB_EVENTS`, so a merge request pipeline
    narrows, records and checks titles the way a pull request run does.
    """
    env = os.environ if environ is None else environ
    if env.get("GITHUB_ACTIONS") == "true":
        forge = "gitea" if env.get("GITEA_ACTIONS") == "true" else "github"
        event = env.get("GITHUB_EVENT_NAME", "")
        return RunContext(
            forge,
            env.get("GITHUB_RUN_ID", ""),
            event,
            env.get("GITHUB_REF", ""),
            _event_head_sha(env),
            _event_base_ref(env),
            env.get(LEG_VARIABLE, ""),
            _event_head_ref(env),
            _event_labels(env),
            env.get("GITHUB_RUN_ATTEMPT", ""),
            _event_pull_request(env),
            _event_is_fork_pr(env, forge=forge, event=event),
        )
    if env.get("GITLAB_CI") == "true":
        parent_source = env.get("WORKSHOP_PARENT_PIPELINE_SOURCE", "").strip()
        source = parent_source or env.get("CI_PIPELINE_SOURCE", "")
        event = GITLAB_EVENTS.get(source, source)
        parent_id = env.get("WORKSHOP_PARENT_PIPELINE_ID", "").strip()
        run_id = parent_id or env.get("CI_PIPELINE_ID", "")
        base_ref = env.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "") or env.get(
            "WORKSHOP_PARENT_MR_TARGET_BRANCH", ""
        )
        head_ref = env.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", "") or env.get(
            "WORKSHOP_PARENT_MR_SOURCE_BRANCH", ""
        )
        return RunContext(
            "gitlab",
            run_id,
            event,
            env.get("CI_COMMIT_REF_NAME", ""),
            env.get("CI_COMMIT_SHA", ""),
            base_ref,
            env.get(LEG_VARIABLE, ""),
            head_ref,
            _event_labels(env),
            pull_request=_event_pull_request(env),
            is_fork_pr=_event_is_fork_pr(env, forge="gitlab", event=event),
        )
    return None


def ci_run(environ: dict[str, str] | None = None) -> RunContext | None:
    """The CI run this process belongs to, or None at a desk.

    Read from the runner's environment, *environ* when given, the
    process's own otherwise: GitHub's and Gitea's ``GITHUB_*``
    variables, GitLab's ``CI_*``. An extension that behaves
    differently in CI asks this, never a variable of one forge.
    """
    return run_context() if environ is None else run_context(environ)


def is_main_push(run: RunContext | None, *, default_branch: str = "main") -> bool:
    """Whether *run* is a push to *default_branch* (never a queue or feature branch).

    Matches both Actions' full ref spelling (``refs/heads/<branch>``) and
    GitLab's short ref name (``<branch>``). Returns False when *run* is None,
    not a ``push`` event, or targets any other branch such as ``livery-queue/**``.
    """
    if run is None or getattr(run, "event", "") != "push":
        return False
    return getattr(run, "ref", "") in (f"refs/heads/{default_branch}", default_branch)
