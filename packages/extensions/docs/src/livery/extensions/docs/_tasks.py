"""The docs extension's verbs, loaded through the extension's entry point.

Importing this module registers the ``docs`` group under the extension's
identity and the ``pre_tasks`` hook that links task names to their pages
on the site. The extension's steps, queries, CI jobs and the site's
theme override are declared in its ``extension.toml``. The base's
plugin never imports it.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from livery.extensions.docs._site import docs_group
from livery.extensions.docs._taskref import task_links
from livery.footman import Invocation, cwd, pre_tasks
from livery.workshop_sdk import TOMLDecodeError, find_workspace_root, open_toml


@pre_tasks
def link_task_pages(inv: Invocation) -> None:
    """Link task names to their pages on the site, when the contract names it.

    The root contract's ``[docs] site-url`` gives the address, and each
    task links to its redirect page there. A configured ``docs-url`` and
    the contract's ``[workspace] docs-url`` come first, whichever hook
    runs first. The contract is read raw: the hook runs on every
    command, ``fm sync`` among them, so an address a link template
    cannot start with is named on stderr and links nothing, and the
    command goes on.
    """
    import sys

    found = find_workspace_root(str(cwd().resolve()))
    if inv.docs_url is not None or found is None:
        return
    root = Path(found)
    try:
        contract = open_toml(root / "workshop.toml")
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return
    workspace = contract.get("workspace")
    if isinstance(workspace, Mapping) and "docs-url" in workspace:
        return
    docs = contract.get("docs")
    site = docs.get("site-url") if isinstance(docs, Mapping) else None
    if not isinstance(site, str) or not site:
        return
    try:
        inv.docs_url = task_links(site)
    except ValueError as error:
        print(
            f"  note: workshop.toml [docs] site-url: {site!r} cannot start a task"
            f" link ({error}); no task links",
            file=sys.stderr,
        )


__all__ = ["docs_group"]
