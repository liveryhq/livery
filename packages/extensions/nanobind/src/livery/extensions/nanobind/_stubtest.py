"""Gate step verifying ``.pyi`` stubs match compiled ``nanobind`` modules."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from livery.extensions import python
from livery.extensions.nanobind import _ci
from livery.workshop_sdk import (
    ExecRequest,
    StepInput,
    UnitResult,
    answer,
    exec_tool,
)


def stubtest(step_input: StepInput) -> UnitResult:
    """Verify *step_input*'s ``.pyi`` stubs via ``python -m mypy.stubtest``."""
    ws_root = Path(str(answer("workshop.workspace-dir")))
    package = _ci.step_package_shim(step_input, ws_root)
    if os.environ.get("WORKSHOP_SKIP_NATIVE_SYNC") == "1":
        print(f"  stubtest: {package.name} skipped (WORKSHOP_SKIP_NATIVE_SYNC=1)")
        return UnitResult(unit=step_input.target, status="skipped")
    modules = python.stubtest_modules(package)
    if not modules:
        return UnitResult(unit=step_input.target, status="ok")
    probe_code = (
        "import importlib, json, sys\n"
        "import mypy.stubtest\n"
        "for mod in json.loads(sys.argv[1]):\n"
        "    importlib.import_module(mod)\n"
    )
    probe = exec_tool(
        ExecRequest(
            argv=(sys.executable, "-c", probe_code, json.dumps(list(modules))),
            cwd=".",
        )
    )
    if probe.exit_code != 0:
        print(
            f"  stubtest: {package.name} native module or mypy unavailable"
            " in .venv; skipping"
        )
        return UnitResult(unit=step_input.target, status="skipped")
    python.verify_native_stubs(
        package,
        ws_root,
        python_executable=sys.executable,
        cwd=ws_root,
        install_mypy=False,
    )
    return UnitResult(unit=step_input.target, status="ok")
