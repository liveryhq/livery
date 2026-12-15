"""The ``workflow`` group: the reserved-branch lifecycles' surface.

``workflow.abort`` stops a reserved workflow, policy layered over the
same teardown mechanism ``fm abandon`` uses. The hidden
``workflow.configure`` asserts repository settings from the workspace
contract, run at birth, as release aftercare, and after an abort.
``workflow.secret.set`` writes CI secrets into their protected scopes,
and ``workflow.secret.delete`` removes them from an environment or
repository scope.
The lifecycle drivers (``workflow.release``, ``workflow.update``)
arrive with their own modules; this one owns what every kind shares.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import livery.footman as footman
from livery import git
from livery.extensions.workflow._workflow_state import (
    TEARDOWN_SAFE,
    WorkflowState,
    WorkflowStatus,
    workflow_states,
    workspace_package_roots,
)
from livery.footman import doc, fail, group, suggest
from livery.forge import Repository
from livery.workshop import (
    GOVERNED_PATHS,
    SCHEDULE_PREFIX,
    assert_configuration,
    contract_changed,
    contract_config,
    governance_paths,
    place_secret,
    reconcile_schedules,
    remove_secret,
    required_context_string,
    this_repository,
    workspace_root,
)

workflow = group("workflow", help="The reserved-branch lifecycles")


def _root() -> Path:
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    return root


def _resolved() -> tuple[Repository, Path]:
    root = _root()
    return this_repository(root), root


def render_workflows(states: tuple[WorkflowStatus, ...]) -> None:
    """Print one line per workflow: name, state, author, the way forward."""
    if not states:
        print("  no reserved workflows in flight")
        return
    for wf in states:
        author = f" ({wf.author})" if wf.author else ""
        extra = f" - {wf.detail}" if wf.detail else ""
        tagged = (
            f" [tagged: {', '.join(wf.tagged)}]"
            if wf.tagged and wf.state is not WorkflowState.SUCCEEDED
            else ""
        )
        print(f"  {wf.name}: {wf.state.value}{author}{extra}{tagged}")


def abort_policy(
    repo: Repository,
    root: Path,
    states: tuple[WorkflowStatus, ...],
    name: str,
    *,
    force: bool,
    base: str = "main",
    interactive: bool = False,
) -> None:
    """The abort's state gates, then the shared teardown."""
    if not states:
        print("  no reserved workflows to abort")
        return
    target: WorkflowStatus | None = None
    if name:
        target = next((wf for wf in states if wf.name == name), None)
        if target is None:
            known = ", ".join(wf.name for wf in states)
            fail(f"no workflow named {name!r}; in flight: {known}")
    elif len(states) == 1:
        target = states[0]
    elif interactive:
        options: list[tuple[str, WorkflowStatus | None]] = [
            (f"{wf.name} ({wf.author or 'unknown author'}, {wf.state.value})", wf)
            for wf in states
        ]
        options.append(("nothing - leave them all running", None))
        picked = footman.select("abort which?", options)
        target = picked if not isinstance(picked, str) else None
        if target is None:
            raise SystemExit("  nothing aborted")
    else:
        listed = "\n".join(
            f"    {footman.prog()} workflow.abort {wf.name}"
            + (f"  ({wf.author}, {wf.state.value})" if wf.author else "")
            for wf in states
        )
        fail(
            "several workflows are in flight, and silence must not pick a"
            f" teardown target. Abort one by name:\n{listed}"
        )
    assert target is not None
    if force and not name and len(states) > 1:
        fail(
            "--force with several workflows in flight needs a name: a bare"
            " force must not sweep what someone else is running"
        )
    if target.state is WorkflowState.UNKNOWN and not force:
        fail(
            f"{target.name}'s state could not be read, and a blip must never"
            " look like permission to tear down. Retry when the forge"
            f" answers, or `{footman.prog()} workflow.abort {target.name}"
            " --force` if you"
            " know it is dead."
        )
    if target.state not in TEARDOWN_SAFE and not force:
        who = target.author or "someone"
        fail(
            f"{target.name} is {target.state.value} ({who}); aborting it"
            " loses in-flight work. Wait for it, coordinate with its"
            f" author, or `{footman.prog()} workflow.abort {target.name}"
            " --force` to tear"
            " it down deliberately."
        )
    from livery.extensions.workflow._submit import teardown_branch

    head_sha = ""
    try:
        head_sha = git.any_head(root, target.branch)
    except Exception:
        head_sha = ""
    teardown_branch(repo, root, target.branch, base)
    _reconcile_configuration(root, head_sha)


def _active_names() -> tuple[str, ...]:
    """The in-flight workflow names, for completion; empty off a workspace."""
    try:
        repo, root = _resolved()
        return tuple(wf.name for wf in workflow_states(repo, root))
    except Exception:
        return ()


@workflow.task(name="abort", interactive=True)
def workflow_abort(
    name: Annotated[
        str,
        suggest(_active_names, strict=False),
        doc("the workflow to stop; bare targets the only one in flight"),
    ] = "",
    force: Annotated[bool, doc("tear down a live or unreadable workflow")] = False,
) -> None:
    """Stop a reserved workflow: disarm, close its PR, tear its branch down."""
    repo, root = _resolved()
    states = workflow_states(repo, root)
    abort_policy(
        repo,
        root,
        states,
        name,
        force=force,
        interactive=footman.attended(),
    )


@workflow.task(name="configure", hidden=True)
def workflow_configure(
    if_changed: Annotated[
        bool, doc("only when HEAD changed a contract or the owners file")
    ] = False,
) -> None:
    """Assert the contract's repository settings; idempotent drift repair."""
    root = _root()
    if if_changed:
        changed = contract_changed(root)
        if not changed:
            print("  no contract or owners path changed in HEAD; nothing to reconcile")
            return
        print(f"  governed paths changed: {', '.join(changed)}")
    assert_configuration(root)


def _spawn_configure() -> footman.Result:
    """Run the configure verb in a fresh process; the reconcile's seam."""
    import sys

    return footman.run(
        [sys.executable, "-m", "livery.footman", "workflow.configure"],
        nofail=True,
        recorded=False,
        cwd=_root(),
    )


def _reconcile_configuration(root: Path, head_sha: str) -> None:
    """Re-assert configuration after an abort; silent when provably unneeded."""
    if head_sha:
        try:
            non_glob = [p for p in governance_paths(root) if "*" not in p]
            roots = workspace_package_roots(root)
            raw_changed = git.run(
                root,
                "diff",
                "--name-only",
                f"origin/main...{head_sha}",
                "--",
                "workshop.toml",
                *[f"{pkg_root}/" for pkg_root in roots],
                *non_glob,
            ).strip()
            static_set = {"workshop.toml", *non_glob}
            changed = "\n".join(
                line
                for line in raw_changed.splitlines()
                if line in static_set or line.endswith("/workshop.toml")
            )
        except Exception:
            changed = "unknown"
        if not changed:
            return
    result = _spawn_configure()
    if result.code != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "(no output)"
        indented = "\n".join(f"  {line}" for line in detail.splitlines())
        print(
            "  note: the configuration could not be re-asserted from here;"
            f" if governance settings changed, `{footman.prog()} workflow.configure`"
            " repairs them (an administrator's token may be needed):\n"
            f"{indented}"
        )


secret = workflow.group("secret", help="Manage CI secrets in protected scopes")


@secret.task(name="set", interactive=True)
def workflow_secret_set(
    name: Annotated[
        str,
        doc("CI secret name (e.g. FORGE_ADMIN_TOKEN, FORGE_TOKEN, PYPI_TOKEN)"),
    ],
    value: Annotated[
        str,
        doc("secret value; omitted prompts securely or reads --from-env"),
    ] = "",
    environment: Annotated[
        str,
        doc("explicit protected environment name (defaults by secret role)"),
    ] = "",
    from_env: Annotated[
        bool,
        doc("read the secret value from the local environment variable <NAME>"),
    ] = False,
    repo: Annotated[
        bool,
        doc(
            "store at repository scope (for forges lacking branch-scoped"
            " secrets such as Gitea)"
        ),
    ] = False,
) -> None:
    """Place a CI secret into its protected scope (or repo scope with ``--repo``)."""
    import getpass
    import os

    root = _root()
    secret_value = value
    if from_env and not secret_value:
        secret_value = os.environ.get(name, "")
        if not secret_value:
            fail(f"--from-env requested but {name} is unset or empty")
    if not secret_value:
        if not footman.attended():
            fail(
                f"no value supplied for {name}: pass --from-env or run"
                " interactively to enter the secret safely"
            )
        secret_value = getpass.getpass(f"Value for {name}: ")
    summary = place_secret(
        root, name, secret_value, environment=environment, repo_scope=repo
    )
    print(f"  {summary}")


@secret.task(name="delete")
def workflow_secret_delete(
    name: Annotated[
        str,
        doc("CI secret name (e.g. FORGE_ADMIN_TOKEN, FORGE_TOKEN, PYPI_TOKEN)"),
    ],
    environment: Annotated[
        str,
        doc("explicit protected environment name (defaults by secret role)"),
    ] = "",
    repo: Annotated[
        bool,
        doc("delete from repository scope instead of a deployment environment"),
    ] = False,
) -> None:
    """Delete a CI secret from its protected environment or repository scope."""
    root = _root()
    summary = remove_secret(root, name, environment=environment, repo_scope=repo)
    print(f"  {summary}")


__all__ = [
    "GOVERNED_PATHS",
    "SCHEDULE_PREFIX",
    "abort_policy",
    "assert_configuration",
    "contract_changed",
    "contract_config",
    "place_secret",
    "reconcile_schedules",
    "remove_secret",
    "render_workflows",
    "required_context_string",
    "secret",
    "workflow",
    "workflow_abort",
    "workflow_configure",
    "workflow_secret_delete",
    "workflow_secret_set",
]
