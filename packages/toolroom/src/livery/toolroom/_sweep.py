"""The store's sweeper: reclaim unreachable objects from the machine's tool store.

Registered under footman's ``footman.sweepers`` entry-point group and run by
``fm janitor`` and the daily collector child. Imports nothing of footman.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from livery.strongroom import LockTimeout, StoreError
from livery.toolroom import Home, default_home


def sweep(**facts: Any) -> list[str]:
    """Run garbage collection on the tool store under ``facts['data_dir']``."""
    data_dir = Path(facts["data_dir"])
    if os.environ.get("TOOLROOM_HOME", "").strip():
        home = default_home()
    elif os.environ.get("FOOTMAN_DATA_DIR", "").strip() or data_dir.name != "footman":
        home = Home.under(data_dir.resolve())
    else:
        home = default_home()
    has_store = (home.store / "strongroom.cbor").is_file()
    has_roots = home.roots.is_dir()
    if not has_store and not has_roots:
        return ["store: no tool store here; nothing swept"]
    dry_run = bool(facts.get("dry_run"))
    raw_max_age = facts.get("max_age_days")
    max_age_days = int(raw_max_age) if raw_max_age is not None else None
    try:
        report = home.gc(dry_run=dry_run, max_age_days=max_age_days)
    except (LockTimeout, StoreError, OSError, ValueError) as error:
        return [f"store: sweep skipped ({error})"]
    verb = "would reclaim" if dry_run else "reclaimed"
    return [
        f"store: gc {home.root}: leases pruned={report.pruned_leases}"
        f" kept={report.kept_leases}, views removed={report.removed_views},"
        f" delegated removed={report.removed_delegated},"
        f" objects swept={report.swept_objects},"
        f" packs compacted={report.compacted_packs},"
        f" {verb} {report.bytes_reclaimed} byte(s)"
    ]
