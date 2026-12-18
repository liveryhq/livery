"""The base's verbs: what importing the workshop's plugin entry registers first.

The plugin entry ([livery.workshop._mount][]) imports this module, then
mounts the extensions the contract lists, each through ``plugin()``
under its own name. Importing this module registers the base's tree
alone (the quality family, the content sync): mounting the further
extensions from inside this import would deliver their tasks under the
base's identity.

Tasks assume the working directory is the workspace root; ``fm`` is
invoked there.
"""

from __future__ import annotations

from collections.abc import Iterator

from livery.footman import (
    Invocation,
    dry_run,
    fail,
    post_tasks,
    pre_tasks,
    task,
    wrap_task,
)
from livery.workshop import (  # noqa: F401
    _ci_tasks,
    _clean,
    _credentials,
    _deploy_tasks,
    _env_tasks,
    _graph,
    _new_project,
    _pr_worktree,
    _provenance,
    _quality,
    _rebase,
    _run,
    _security,
    _shell,
    _sparse,
    _speed_tasks,
    _store_tasks,
    _sync,
    _templates,
    _tool_tasks,
)

# Importing registers each module's tasks with footman.
from livery.workshop import _steps as _steps_module


@task(effect="query")
def extensions() -> None:
    """Print the workspace's extensions in mount order.

    The lists are the whole of discovery: what shapes this repository
    is exactly what it prints, and the instance's own files always
    win last. The extensions a package's set holds come first, each
    with the packages whose sets hold it, then ``[workspace]
    extensions``.
    """
    from livery.workshop._extensions import (
        describe_extensions,
        missing_list,
        workspace_root,
    )

    root = workspace_root()
    if root is None:
        print("  no workspace: no workshop.toml above the working directory")
        return
    if why := missing_list(root):
        fail(why)

    try:
        lines = describe_extensions()
    except RuntimeError as error:
        fail(str(error))
    for line in lines:
        print(line)
    print("  ... then the instance's own files, which always win")


@pre_tasks
def link_task_names(inv: Invocation) -> None:
    """Link task names to the contract's ``[workspace] docs-url``, when it sets one.

    A configured ``docs-url`` comes first, and an extension that links
    task names to pages of its own leaves this key's template in place.
    The contract is read raw, as the mount reads it: the hook runs on
    every command, ``fm sync`` among them, so a template footman cannot
    fill is named on stderr and links nothing, and the command goes on.
    """
    import tomllib

    from livery.workshop._extensions import _note, _workspace_table, workspace_root

    _security.set_active_tasks(inv.tasks)
    root = workspace_root()
    if inv.docs_url is not None or root is None:
        return
    try:
        workspace = _workspace_table(root) or {}
    except (OSError, tomllib.TOMLDecodeError):
        return
    template = workspace.get("docs-url")
    if not isinstance(template, str):
        # Absent, or a value the contract's judge refuses by name.
        return
    try:
        inv.docs_url = template
    except ValueError as error:
        _note(f"workshop.toml [workspace] docs-url: {error}; no task links")


@post_tasks
def clear_active_tasks(inv: Invocation) -> None:
    """Release the invocation's composed task view once the run completes."""
    del inv
    _security.set_active_tasks(None)


@wrap_task
def forge_dry_run_fence(inv: Invocation, task_handle: object) -> Iterator[None]:
    """Arm livery.forge's dry-run HTTP write fence around tasks under --dry-run."""
    del inv, task_handle
    if not dry_run():
        yield
        return
    from livery.forge import dry_run_guard

    with dry_run_guard(True):
        yield


# The phase verbs, generated from the steps registered above: every
# module that registers a step was imported first.
_steps_module.generate_verbs()
