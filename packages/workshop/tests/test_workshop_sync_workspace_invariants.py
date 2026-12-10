"""Checkout-wide sync invariants for this repository.

Kept separate from the isolated ``tmp_path`` unit suite in
``test_workshop_sync.py`` because syncing this repository's root reads
every workspace extension and package contract, which widens
test-narrowing dependencies across the whole workspace.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery.workshop._sync import sync_workspace

#: This repository's root, which the dogfood sync invariant reads.
ROOT = Path(__file__).resolve().parents[3]


def _tracked_state() -> str:
    return subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_the_monorepo_is_in_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    # The dogfood check. A fresh checkout has no .workshop/ and no
    # materialised links (both gitignored), so the first sync may
    # speak; after it, a second run says nothing and no tracked file
    # changed, so the committed state and the shipped content agree.
    import os

    import livery.workshop

    if not Path(livery.workshop.__file__).resolve().is_relative_to(ROOT):
        # The release train's isolated leg runs this suite against the
        # installed wheel; syncing the monorepo from there would
        # re-point the repository's real links at the scratch venv.
        # The dogfood check means the editable checkout syncing itself.
        pytest.skip("dogfood: only the editable checkout syncs itself")
    from livery.workshop import _steps
    from livery.workshop._extensions import (
        declaration,
        enabled_steps,
        extension_names,
        register_declared,
    )
    from livery.workshop._forge_config import CACHE_DIR_ENV
    from livery.workshop._fragment_engine import read_forge_config_pin

    # When the checkout itself is governed by a pinned workshop-config (for
    # example inside a lodge), point the read-only cache lookup at the host's
    # workshop-config cache because pytest isolates FOOTMAN_DATA_DIR.
    if read_forge_config_pin(ROOT) and not os.environ.get(CACHE_DIR_ENV):
        from livery.footman import _paths

        with monkeypatch.context() as env_ctx:
            env_ctx.delenv("FOOTMAN_DATA_DIR", raising=False)
            host_wc = _paths.footman_data_dir() / "workshop-config"
        if host_wc.is_dir():
            monkeypatch.setenv(CACHE_DIR_ENV, str(host_wc))

    # A sync runs after the mount, which registers the listed
    # extensions' steps and with them what they deliver; the registry
    # is put back after.
    state = _steps.snapshot()
    try:
        enabled = enabled_steps(ROOT)
        for name in extension_names(ROOT):
            found = declaration(name)
            if found is not None:
                register_declared(name, found.additions, enabled=enabled)
        before = _tracked_state()
        first = sync_workspace(ROOT)
        assert sync_workspace(ROOT) == []
        after = _tracked_state()
    finally:
        _steps.restore(state)
    # A failure names what moved, so a runner-only difference is readable
    # from the log alone.
    moved = subprocess.run(
        ["git", "diff", "--", "pyproject.toml", ".workshop-rendered", ".gitignore"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert after == before, f"{first}\n{moved}"
