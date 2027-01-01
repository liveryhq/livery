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
from typing import Annotated

from livery.footman import (
    Invocation,
    doc,
    dry_run,
    fail,
    group,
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
    _store_tasks,
    _sync,
    _templates,
    _tool_tasks,
)

# Importing registers each module's tasks with footman.
from livery.workshop import _steps as _steps_module


@task(effect="query")
def extensions(
    all_: Annotated[
        bool, doc("include every installed extension, not just this workspace's")
    ] = False,
    tag: Annotated[
        str, doc("filter to extensions with this tag (comma-separated for multiple)")
    ] = "",
    search: Annotated[
        str, doc("filter by text across name, description, tags, and tools")
    ] = "",
    origin: Annotated[
        str, doc("filter by origin: official, third-party, or local")
    ] = "",
) -> list[dict[str, object]]:
    """Print or query extensions.

    With no flags, prints this workspace's extensions in mount order. Pass
    ``--all`` to include every installed extension, or ``--tag``, ``--search``,
    and ``--origin`` to filter. Pass global ``fm --json extensions`` to read
    the structured list in ``returned``.
    """
    from livery.workshop._extensions import (
        describe_extensions,
        extension_query_payload,
        format_extension_query,
        missing_list,
        query_extensions,
        workspace_root,
    )

    if not any((all_, tag, search, origin)):
        root = workspace_root()
        if root is None:
            print("  no workspace: no workshop.toml above the working directory")
            return []
        if why := missing_list(root):
            fail(why)

        try:
            lines = describe_extensions()
            items = query_extensions()
        except RuntimeError as error:
            fail(str(error))
        for line in lines:
            print(line)
        print("  ... then the instance's own files, which always win")
        return extension_query_payload(items)

    if not all_:
        root = workspace_root()
        if root is None:
            print("  no workspace: no workshop.toml above the working directory")
            return []
        if why := missing_list(root):
            fail(why)

    try:
        items = query_extensions(
            include_all=all_, tag=tag, search=search, origin=origin
        )
    except (RuntimeError, ValueError) as error:
        fail(str(error))
    for line in format_extension_query(items):
        print(line)
    return extension_query_payload(items)


@pre_tasks
def link_task_names(inv: Invocation) -> None:
    """Link task names to the contract's ``[workspace] docs-url``, when it sets one.

    A configured ``docs-url`` comes first, and an extension that links
    task names to pages of its own leaves this key's template in place.
    The contract is read raw, as the mount reads it: the hook runs on
    every command, ``fm sync`` among them, so a template footman cannot
    fill is named on stderr and links nothing, and the command goes on.
    """
    from livery.workshop._extensions import _note, _workspace_table, workspace_root
    from livery.workshop._toml import TOMLDecodeError

    _security.set_active_tasks(inv.tasks)
    root = workspace_root()
    if inv.docs_url is not None or root is None:
        return
    try:
        workspace = _workspace_table(root)
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return
    if workspace is None:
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


@wrap_task
def sdk_host_task_binding(inv: Invocation, task_handle: object) -> Iterator[None]:
    """Bind a `WorkshopSdkHost` around Footman CLI tasks running in a workspace."""
    from livery.workshop import _sdk_host

    del inv
    with _sdk_host.bind_for_cli_task(task_handle):
        yield


# The phase verbs, generated from the steps registered above: every
# module that registers a step was imported first.
_steps_module.generate_verbs()

graph = group("graph", help="The workspace dependency graph")


@graph.task(name="affected", effect="query")
def graph_affected(base: str = "main") -> None:
    """Print the affected packages for this branch, one per line.

    Args:
        base: the branch the change will merge into
    """
    from livery import git
    from livery.workshop._extensions import workspace_root

    root = workspace_root()
    if root is None:
        print("  no workspace: no workshop.toml above the working directory")
        return
    git.fetch(root)
    affected = _graph.affected_packages(root, base=base)
    if affected is None:
        print("  everything: a change outside the packages configures every gate")
        return
    if not affected:
        print("  nothing: the branch changes no files")
        return
    for package in affected:
        print(f"  {package.path} ({package.name})")
