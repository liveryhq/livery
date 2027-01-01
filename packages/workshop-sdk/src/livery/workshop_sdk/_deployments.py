"""Where a workspace publishes to, and what publishing did."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeAlias

from livery.workshop_sdk._asking import ask_workspace
from livery.workshop_sdk._records import value_record

TargetMode: TypeAlias = Literal["normal", "local", "skipped"]
"""How a destination runs: as configured, against this machine, or not at all."""


@value_record
@dataclass(frozen=True)
class DeployResult:
    """Outcome of deploying one resolved destination target."""

    target_name: str
    kind: str
    provider: str
    mode: TargetMode
    destination: str = ""
    preview_url: str = ""
    files_written: int = 0
    files_skipped: int = 0
    files_deleted: int = 0
    dry_run: bool = False
    skip_reason: str = ""


@value_record
@dataclass(frozen=True)
class Destination:
    """One ``[[destinations.<kind>]]`` entry, as this machine or CI publishes to it.

    Attributes:
        name: The entry's name.
        kind: The kind of thing it takes, such as ``site``.
        provider: What publishes to it.
        mode: How it runs.
        skip_reason: Why a skipped one does not run.
        published_here: Whether the verb that built the artifact publishes
            it. A CI job of its own publishes to the others.
    """

    name: str
    kind: str
    provider: str
    mode: TargetMode
    skip_reason: str = ""
    published_here: bool = False


def destinations(root: Path, kind: str) -> tuple[Destination, ...]:
    """Every destination of *kind* the workspace at *root* publishes to."""
    return tuple(ask_workspace("publish-destinations", root, kind=kind))


def deploy_destination(root: Path, destination: Destination) -> None:
    """Publish what the workspace at *root* built to *destination*."""
    ask_workspace(
        "deploy-destination", root, kind=destination.kind, name=destination.name
    )
