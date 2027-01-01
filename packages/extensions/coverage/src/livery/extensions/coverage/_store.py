"""The state store the coverage record and the marks are kept in."""

from __future__ import annotations

from pathlib import Path

from livery import git
from livery.workshop_sdk import state_store_settings


def state_store(root: Path) -> git.StateStore:
    """Open the state store of *root*, with the policy the workshop gives it."""
    settings = state_store_settings(root)
    name, address = settings["identity"]
    return git.StateStore(
        root,
        in_ci=bool(settings["in_ci"]),
        identity=(str(name), str(address)),
        snapshot_variable=str(settings["snapshot_variable"]),
        prog=str(settings["prog"]),
    )
