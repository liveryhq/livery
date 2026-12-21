"""Gate step verifying ``.pyi`` stubs match compiled ``nanobind`` modules."""

from __future__ import annotations

import json
import os
import sys
from typing import TYPE_CHECKING

import livery.footman as footman
from livery.extensions import python

if TYPE_CHECKING:
    from livery.workshop import PhaseContext


def stubtest(ctx: PhaseContext) -> None:
    """Verify *ctx.member*'s ``.pyi`` stubs via ``python -m mypy.stubtest``.

    Runs in the workspace's ``.venv`` when the native module is importable
    and ``mypy`` is present; skips cleanly when ``WORKSHOP_SKIP_NATIVE_SYNC=1``
    or when the native module is not yet built in ``.venv``.
    """
    package = ctx.member
    if os.environ.get("WORKSHOP_SKIP_NATIVE_SYNC") == "1":
        print(f"  stubtest: {package.name} skipped (WORKSHOP_SKIP_NATIVE_SYNC=1)")
        return
    modules = python.stubtest_modules(package)
    if not modules:
        return
    probe_code = (
        "import importlib, json, sys\n"
        "import mypy.stubtest\n"
        "for mod in json.loads(sys.argv[1]):\n"
        "    importlib.import_module(mod)\n"
    )
    probe = footman.run(
        [sys.executable, "-c", probe_code, json.dumps(list(modules))],
        cwd=ctx.root,
        nofail=True,
        recorded=False,
    )
    if probe.code != 0:
        print(
            f"  stubtest: {package.name} native module or mypy unavailable"
            " in .venv; skipping"
        )
        return
    python.verify_native_stubs(
        package,
        ctx.root,
        python_executable=sys.executable,
        cwd=ctx.root,
        install_mypy=False,
    )
