"""Every name a Python package exports has a docstring published in the reference."""

from __future__ import annotations

import ast
import itertools
import json
import os
import sys
from pathlib import Path

import livery.footman as footman
from livery.extensions.mkdocstrings._pages import roots
from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    StepInput,
    UnitResult,
    answer,
)
from livery.workshop_sdk import (
    exec as sdk_exec,
)

#: The step, as the gate names it.
STEP = "lint.docstrings"


def assignment_docstrings(src: Path) -> set[str]:
    """The names under *src* documented by a string literal under their assignment."""
    documented: set[str] = set()
    for module in sorted(src.rglob("*.py"), key=lambda p: p.as_posix()):
        body = ast.parse(module.read_text("utf-8")).body
        for first, second in itertools.pairwise(body):
            if not (
                isinstance(second, ast.Expr)
                and isinstance(second.value, ast.Constant)
                and isinstance(second.value.value, str)
                and second.value.value.strip()
            ):
                continue
            if isinstance(first, ast.AnnAssign) and isinstance(first.target, ast.Name):
                documented.add(first.target.id)
            elif isinstance(first, ast.Assign):
                documented.update(
                    target.id
                    for target in first.targets
                    if isinstance(target, ast.Name)
                )
    return documented


#: Run in the workspace's interpreter: imports each named package and
#: prints, as JSON, the exports with neither a docstring nor a
#: documented assignment, and the packages that are not installed.
_PROBE = """
import importlib, json, os, pathlib, sys
missing = []
absent = []
skip_native = os.environ.get("WORKSHOP_SKIP_NATIVE_SYNC") == "1"
for dotted, src_str, documented in json.loads(sys.stdin.read()):
    try:
        module = importlib.import_module(dotted)
    except ModuleNotFoundError as error:
        err_name = error.name
        is_self = err_name is not None and (
            dotted == err_name or dotted.startswith(f"{err_name}.")
        )
        is_native_sub = (
            err_name is not None
            and err_name.startswith(f"{dotted}.")
            and (
                skip_native
                or pathlib.Path(src_str, *err_name.split("."))
                .with_suffix(".pyi")
                .is_file()
            )
        )
        if not (is_self or is_native_sub):
            raise
        absent.append(dotted)
        continue
    for name in getattr(module, "__all__", ()):
        if name in documented:
            continue
        if not (getattr(getattr(module, name), "__doc__", None) or "").strip():
            missing.append(f"{dotted}.{name}")
print(json.dumps({"missing": missing, "absent": absent}))
"""


def undocumented_exports(root: Path, members: list[Path]) -> list[str]:
    """The exports of *members* that carry no docstring, as dotted names."""
    del root
    targets: list[tuple[str, str, list[str]]] = []
    for member in members:
        src = member / "src"
        if not src.is_dir():
            continue
        documented = sorted(assignment_docstrings(src))
        targets += [
            (".".join(pkg_root.relative_to(src).parts), str(src), documented)
            for pkg_root in roots(src)
            if pkg_root != src
        ]
    if not targets:
        return []
    result = sdk_exec(
        ExecRequest(
            (sys.executable, "-c", _PROBE),
            env={"LLVM_PROFILE_FILE": os.devnull},
            stdin=json.dumps(targets).encode("utf-8"),
        )
    )
    if result.exit_code != 0:
        fail(
            f"the docstring probe exited {result.exit_code} importing the members:\n"
            f"{result.stderr_text.rstrip()}"
        )
    found = json.loads(result.stdout_text)
    for dotted in found["absent"]:
        print(
            f"  {STEP}: {dotted} skips (not installed;"
            f" `{footman.prog()} sync` installs it)"
        )
    return [str(name) for name in found["missing"]]


def docstrings_run(step: StepInput) -> UnitResult:
    """Refuse an export without a docstring: the lint phase's step."""
    root = Path(str(answer("workshop.workspace-dir")))
    members = [root / unit for unit in step.units if unit and unit != "."]
    missing = undocumented_exports(root, members)
    if missing:
        fail(
            "exports without a docstring: "
            + ", ".join(missing)
            + "; the published API page shows each one"
        )
    return UnitResult(unit=step.target, status="ok")
