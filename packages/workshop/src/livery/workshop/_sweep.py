"""What the workshop leaves in the runner's directories, and the sweep that bounds it.

This module is the base workshop's sweeper, registered under footman's
``footman.sweepers`` entry point and run by ``fm janitor`` and the daily
collector child. It bounds every declared series of the state store
([livery.workshop._series][]) in the run's scope (the checkout's local
series on a machine, the remote series too inside CI) and reports any
unexpected files in the runner's config directory. Merged worktree and
branch cleanup belongs to the ``workflow`` extension's sweeper; the e2e
loop workspace report belongs to ``livery-workshop-e2e``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

#: What the config directory is for; anything else is reported.
CONFIG_OWN = ("config.toml", ".repo.shared.env", "__pycache__")


def sweep(
    *, data_dir: Path, config_dir: Path, dry_run: bool, now: datetime, **facts: Any
) -> list[str]:
    """The base workshop's sweep, footman's sweeper contract; the lines to print.

    The state store's series are the checkout's: the one above the
    working directory, or the ``root`` among *facts* when one is
    given, ``None`` for no checkout at all.
    """
    del data_dir
    from livery.workshop._extensions import workspace_root

    root = facts["root"] if "root" in facts else workspace_root()
    lines = sweep_store(root, dry_run=dry_run, now=now)
    lines += report_config(config_dir)
    return lines


def sweep_store(root: Path | None, *, dry_run: bool, now: datetime) -> list[str]:
    """Bound every declared series of the state store in the run's scope; the lines."""
    from contextlib import nullcontext

    from livery.git import remote_snapshot
    from livery.git import sweep as sweep_series
    from livery.workshop._ci_context import run_context, state_store
    from livery.workshop._proved import sweep_proved_store
    from livery.workshop._series import declared

    if root is None:
        return ["state store: no checkout here; nothing swept"]
    remote = run_context() is not None
    # One listing of the remote namespace; each sweep fetches only the refs it
    # actually inspects instead of pulling every proved-parts blob upfront.
    scope = remote_snapshot(state_store(root)) if remote else nullcontext()
    with scope:
        lines = sweep_series(
            state_store(root), declared(root), remote=remote, dry_run=dry_run, now=now
        )
        if remote:
            lines += sweep_proved_store(root, dry_run=dry_run, now=now)
    return [f"state store: {line.strip()}" for line in lines]


def report_config(config_dir: Path) -> list[str]:
    """Name what sits in the config directory beside the user's own files."""
    from livery.footman import tasks_file_name

    if not config_dir.is_dir():
        return []
    own = {*CONFIG_OWN, tasks_file_name()}
    foreign = sorted(p.name for p in config_dir.iterdir() if p.name not in own)
    if not foreign:
        return []
    return [
        f"config: {name} is not the config, the tasks file, or the shared env;"
        " yours to remove"
        for name in foreign
    ]
