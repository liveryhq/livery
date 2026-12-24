"""Install Git LFS's hooks and materialise unsmudged LFS pointers: the sync step."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import livery.footman as footman
from livery.footman import fail

if TYPE_CHECKING:
    from livery.workshop import PhaseContext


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


def _pull_env() -> dict[str, str] | None:
    """Environment for ``git lfs pull``: non-interactive, no host helpers in CI."""
    if not os.environ.get("CI"):
        return None
    cur = footman.current()
    env = dict(cur.env if cur.in_task else os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    existing = env.get("GIT_CONFIG_PARAMETERS", "").strip()
    entry = "'credential.helper='"
    env["GIT_CONFIG_PARAMETERS"] = f"{existing} {entry}" if existing else entry
    return env


def install(ctx: PhaseContext) -> None:
    """Install LFS's hooks and filter configuration, and pull unsmudged pointers.

    ``git lfs install --local`` writes the hooks and the checkout's
    filter configuration only where they are missing, so a sync that
    finds them in place changes nothing. ``git lfs ls-files`` then
    checks whether any tracked LFS files are still unsmudged pointers
    (for example after a CI checkout without host ``git-lfs`` or a
    fresh clone on a machine without ``git-lfs`` installed). When none
    are pointers, nothing is printed and no network call is made. When
    pointers exist, ``--offline`` skips the download with a notice and
    an online sync announces the download and streams ``git lfs pull``
    live through the pinned ``git_lfs`` tool. A workspace that is not a
    git checkout gets nothing.

    Raises:
        Failed: when ``git lfs install --local`` or ``git lfs pull``
            exits non-zero, with git-lfs's own words.
    """
    import livery.toolroom.tools as tools

    if not (ctx.root / ".git").exists():
        return
    base_env: dict[str, str] | None = None
    if tools.Tool.is_live(tools.git_lfs):
        from livery.workshop import deployed_tool

        lfs_bin = deployed_tool(ctx.root, "git_lfs", "git-lfs")
        base_env = dict(os.environ)
        existing = base_env.get("PATH", "")
        base_env["PATH"] = (
            f"{lfs_bin.parent}{os.pathsep}{existing}"
            if existing
            else str(lfs_bin.parent)
        )
    result = tools.git_lfs.opts(
        cwd=ctx.root, env=base_env, nofail=True, recorded=False
    )("install", "--local")
    if result.code != 0:
        fail(f"git lfs install --local failed: {result.stderr.strip()}")
    listed = tools.git_lfs.opts(
        cwd=ctx.root, env=base_env, nofail=True, recorded=False
    )("ls-files")
    if listed.code != 0:
        return
    pending = _unsmudged_count(listed.stdout)
    if pending == 0:
        return
    if ctx.offline:
        print(
            f"  sync.lfs: {pending} Git LFS file(s) still pointers (--offline);"
            " run fm sync when online",
            flush=True,
        )
        return
    print(f"  sync.lfs: downloading {pending} Git LFS file(s)...", flush=True)
    pull_env = _pull_env()
    if base_env is not None:
        merged = dict(pull_env if pull_env is not None else base_env)
        if pull_env is not None:
            merged["PATH"] = base_env["PATH"]
        pull_env = merged
    pull = tools.git_lfs.opts(
        cwd=ctx.root,
        capture=False,
        nofail=True,
        recorded=False,
        env=pull_env,
    )("pull")
    if pull.code != 0:
        detail = pull.stderr.strip()
        suffix = f": {detail}" if detail else f" (exit {pull.code})"
        fail(f"git lfs pull failed{suffix}")
