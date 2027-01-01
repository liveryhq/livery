"""Install Git LFS's hooks and materialise unsmudged LFS pointers: the sync step."""

from __future__ import annotations

import os

from livery.workshop_sdk import (
    ExecRequest,
    StepInput,
    UnitResult,
    list_dir,
)
from livery.workshop_sdk import (
    exec as sdk_exec,
)


def _unsmudged_count(listing: str) -> int:
    """Count pointer-only entries in ``git lfs ls-files`` output.

    Each line has the form ``<oid10> <flag> <path>`` where ``*`` marks a
    materialised file in the working tree and ``-`` marks an unsmudged
    pointer.
    """
    count = 0
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[1] == "-":
            count += 1
    return count


def _pull_env() -> dict[str, str]:
    """Environment overrides for ``git lfs pull``: non-interactive in CI."""
    if not os.environ.get("CI"):
        return {}
    existing = os.environ.get("GIT_CONFIG_PARAMETERS", "").strip()
    entry = "'credential.helper='"
    combined = f"{existing} {entry}" if existing else entry
    return {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_PARAMETERS": combined,
    }


def install(step: StepInput) -> UnitResult | None:
    """Install LFS's hooks and filter configuration, and pull unsmudged pointers.

    ``git lfs install --local`` writes the hooks and the checkout's
    filter configuration only where they are missing, so a sync that
    finds them in place changes nothing. ``git lfs ls-files`` then
    checks whether any tracked LFS files are still unsmudged pointers.
    When none are pointers, nothing is printed and no network call is
    made. When pointers exist, ``--offline`` skips the download with a
    notice and an online sync announces the download and runs
    ``git lfs pull`` through the pinned ``git_lfs`` tool. A workspace
    that is not a git checkout gets nothing.
    """
    if not any(entry.name == ".git" for entry in list_dir(".")):
        return None
    result = sdk_exec(ExecRequest(("git-lfs", "install", "--local")))
    if result.exit_code != 0:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        return UnitResult(
            unit=".",
            status="failed",
            message=f"git lfs install --local failed: {err}",
        )
    listed = sdk_exec(ExecRequest(("git-lfs", "ls-files")))
    if listed.exit_code != 0:
        return None
    pending = _unsmudged_count(listed.stdout.decode("utf-8", errors="replace"))
    if pending == 0:
        return None
    if bool(step.config.get("offline", False)):
        print(
            f"  sync.lfs: {pending} Git LFS file(s) still pointers (--offline);"
            " run fm sync when online",
            flush=True,
        )
        return None
    print(f"  sync.lfs: downloading {pending} Git LFS file(s)...", flush=True)
    pull = sdk_exec(ExecRequest(("git-lfs", "pull"), env=_pull_env()))
    if pull.exit_code != 0:
        detail = pull.stderr.decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else f" (exit {pull.exit_code})"
        return UnitResult(
            unit=".",
            status="failed",
            message=f"git lfs pull failed{suffix}",
        )
    return UnitResult(unit=".", status="ok")
