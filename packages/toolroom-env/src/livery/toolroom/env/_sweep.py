"""The store's sweeper: reclaim unreachable objects from the machine's tool store.

Registered under footman's ``footman.sweepers`` entry-point group and run by
``fm janitor`` and the daily collector child. Imports nothing of footman.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from livery.toolroom.env import Home


def sweep(**facts: Any) -> list[str]:
    """Sweep unreached objects from the tool store under ``facts['data_dir']``."""
    home = Home.under(Path(facts["data_dir"]))
    if not (home.store / "strongroom.cbor").is_file():
        return ["store: no tool store here; nothing swept"]
    if facts.get("dry_run"):
        return [f"store: {home.store} sweep skipped under --dry-run"]
    removed, error = home.sweep()
    if error:
        return [f"store: sweep skipped ({error})"]
    return [f"store: {removed} unreached object(s) swept from {home.store}"]
