"""The one way the workshop runs uv.

Every uv invocation goes through livery.workshop._uv.run_uv, so
capture, the working directory, and the failure shape cannot drift
between call sites: a failure is uv's own words, raised through
footman's fail.
"""

from __future__ import annotations

import os
from pathlib import Path

import livery.toolroom.tools as tools
from livery import git
from livery.footman import fail


def run_uv(*args: str, root: Path) -> None:
    """Run ``uv *args`` at *root*; a failure carries uv's own words.

    Inside an active sparse checkout, ``sync`` executes against a
    cone-scoped workspace projection under ``.workshop/sparse/`` targeting
    ``root/.venv`` so root manifests and ``uv.lock`` stay untouched on disk.
    """
    from livery.workshop._sparse import cleanup_uv_projection, project_uv_workspace

    if args and args[0] == "sync" and git.is_sparse_checkout(root):
        proj_dir = project_uv_workspace(root)
        if proj_dir is not None:
            env = {
                **os.environ,
                "UV_PROJECT_ENVIRONMENT": str((root / ".venv").resolve()),
            }
            result = tools.uv.opts(cwd=proj_dir, env=env, nofail=True, recorded=False)(
                *args
            )
        else:
            result = tools.uv.opts(cwd=root, nofail=True, recorded=False)(*args)
    else:
        if args and args[0] == "sync":
            cleanup_uv_projection(root)
        result = tools.uv.opts(cwd=root, nofail=True, recorded=False)(*args)
    if result.code != 0:
        fail(
            f"uv {' '.join(args)} exited {result.code}:\n{result.stdout}{result.stderr}"
        )
