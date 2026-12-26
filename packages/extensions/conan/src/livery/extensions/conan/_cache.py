"""Conan cache preparation and pruning hooks for ``[ci.cache]``."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import livery.toolroom.tools as tools

if TYPE_CHECKING:
    from pathlib import Path


def _run_conan(cache_dir: Path, *args: str) -> bool:
    try:
        result = tools.conan.opts(
            nofail=True,
            recorded=False,
            env={**os.environ, "CONAN_HOME": str(cache_dir)},
        )(*args)
    except OSError:
        return False
    return result.code == 0


def prepare_conan_cache(cache_dir: Path) -> str:
    """Remove stored Conan credentials and clean build/source/download scratch.

    Keeps ``remotes.json`` and built binary packages intact while stripping
    ``credentials.json`` and invoking ``conan remote logout "*"`` followed by
    ``conan cache clean "*" -b -s -d``.
    """
    if not cache_dir.is_dir():
        return ""
    removed_creds = False
    creds = cache_dir / "credentials.json"
    if creds.is_file() or creds.is_symlink():
        creds.unlink()
        removed_creds = True
    _run_conan(cache_dir, "remote", "logout", "*")
    cleaned = _run_conan(cache_dir, "cache", "clean", "*", "-b", "-s", "-d")
    cred_note = "removed credentials" if removed_creds else "no credentials"
    clean_note = "cleaned scratch" if cleaned else "clean skipped"
    return f"conan cache: {cred_note}; {clean_note}"


def prune_conan_cache(cache_dir: Path) -> None:
    """Clean Conan build, source, and download scratch while keeping binaries."""
    if not cache_dir.is_dir():
        return
    _run_conan(cache_dir, "cache", "clean", "*", "-b", "-s", "-d")
