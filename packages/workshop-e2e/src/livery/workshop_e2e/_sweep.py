"""Janitor sweeper reporting the e2e loop workspace size."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import livery.footman as footman

#: The e2e loop's workspace directory under the runner's data directory.
LOOP = "workshop-e2e"


def sweep(
    *, data_dir: Path, config_dir: Path, dry_run: bool, now: datetime, **facts: Any
) -> list[str]:
    """Report the loop workspace size; kept because ``fm ci.e2e`` reuses it."""
    del config_dir, dry_run, now, facts
    return report_loop(data_dir / LOOP)


def report_loop(home: Path) -> list[str]:
    """The loop's workspace by size, kept: `fm ci.e2e` reuses it."""
    if not home.is_dir():
        return []
    total = sum(p.stat().st_size for p in home.rglob("*") if p.is_file())
    return [
        f"loop workspace: {total / 1e6:.0f} MB at {home};"
        f" kept for `{footman.prog()} ci.e2e`"
    ]
