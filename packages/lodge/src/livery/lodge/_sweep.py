"""Janitor sweeper reporting lodge environment and shared cache disk usage."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import livery.footman as footman


def _dir_bytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def report_lodges(home: Path) -> list[str]:
    """Report disk usage for lodge environments and shared caches under *home*."""
    lines: list[str] = []
    envs = home / "envs"
    if envs.is_dir():
        active = [
            child
            for child in sorted(envs.iterdir())
            if child.is_dir() and (child / "lodge.toml").is_file()
        ]
        if active:
            total = sum(_dir_bytes(child) for child in active)
            lines.append(
                f"lodges: {len(active)} environment(s), {total / 1e6:.0f} MB at {envs};"
                f" inspect with `{footman.prog()} lodge.ls`"
            )
    caches = home / "cache"
    if caches.is_dir():
        total = _dir_bytes(caches)
        if total:
            lines.append(
                f"lodge cache: {total / 1e6:.0f} MB at {caches};"
                f" clear with `{footman.prog()} lodge.rm --purge-cache`"
            )
    return lines


def sweep(
    *, data_dir: Path, config_dir: Path, dry_run: bool, now: datetime, **facts: Any
) -> list[str]:
    """Footman sweeper entry point reporting lodge disk usage."""
    del config_dir, dry_run, now, facts
    return report_lodges(data_dir / "lodge")
