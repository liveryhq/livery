"""Gate step verifying ``.pyi`` stubs match compiled ``maturin`` modules."""

from __future__ import annotations

import json
import os
import sys
from typing import TYPE_CHECKING

import livery.extensions.python as python
import livery.footman as footman

if TYPE_CHECKING:
    from livery.workshop import PhaseContext


def stubtest(ctx: PhaseContext) -> None:
    """Verify *ctx.member*'s ``.pyi`` stubs via ``python -m mypy.stubtest``.

    Skips cleanly when ``WORKSHOP_SKIP_NATIVE_SYNC=1`` or when the compiled
    module or ``mypy`` is not installed in ``.venv``.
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
    stub_env = {**os.environ, "LLVM_PROFILE_FILE": os.devnull}
    stub_cwd = ctx.root / ".workshop" / ".cache" / "stubtest" / package.path
    stub_cwd.mkdir(parents=True, exist_ok=True)
    probe = footman.run(
        [sys.executable, "-c", probe_code, json.dumps(list(modules))],
        cwd=stub_cwd,
        env=stub_env,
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
        cwd=stub_cwd,
        env=stub_env,
        install_mypy=False,
    )
