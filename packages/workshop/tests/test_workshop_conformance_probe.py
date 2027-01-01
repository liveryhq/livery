"""A conformance probe whose import ends the interpreter.

A process that ends itself records no reads. Such a file runs on every change
to anything the workshop depends on, so this one holds no other test.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import livery.footman as footman
from livery.workshop.testing import CLAUSES, Subject


def _count_runs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every process footman starts from here on, by its command line."""
    started: list[list[str]] = []
    run = footman.run

    def counted(argv: list[str], **options: Any) -> Any:
        started.append(argv)
        return run(argv, **options)

    monkeypatch.setattr(footman, "run", counted)
    return started


def test_each_reference_s_module_is_judged_alone_whatever_its_siblings_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "acme_kit_probed"
    package.mkdir()
    judged = "def judged(ctx):\n    del ctx\n"
    # One ends the process, one raises, one registers and one only defines.
    (package / "_dies.py").write_text(f"import os\n\n\n{judged}\n\nos._exit(3)\n")
    (package / "_raises.py").write_text(
        f'{judged}\n\nraise RuntimeError("no such tool")\n'
    )
    (package / "_registers.py").write_text(
        "from livery.workshop._steps import StepRecord, register_step\n\n\n"
        f"{judged}\n\n"
        'register_step(StepRecord("acme", "lint", judged))\n'
    )
    # Importing it loads the sibling that registers, so it registers too.
    (package / "_imports.py").write_text(
        f"from acme_kit_probed import _registers as _registers\n\n\n{judged}"
    )
    (package / "_pure.py").write_text(f'print("loaded")\n\n\n{judged}')
    declaration = package / "extension.toml"
    monkeypatch.syspath_prepend(str(tmp_path))
    started = _count_runs(monkeypatch)
    (clause,) = (c for c in CLAUSES if c.name == "references-register-nothing")

    def broken(*modules: str) -> dict[str, str]:
        declaration.write_text(
            "".join(
                f"[phases.lint.acme{module.replace('_', '-')}]\n"
                f'main = "acme_kit_probed.{module}:judged"\n'
                "inputs = { always = true }\n"
                for module in modules
            )
        )
        lines = [str(found) for found in clause.judge(Subject("acme_kit_probed"))]
        return {
            module: line
            for module in modules
            for line in lines
            if f"acme_kit_probed.{module}," in line
        }

    found = broken("_registers", "_imports", "_dies", "_raises", "_pure")
    assert set(found) == {"_registers", "_imports", "_dies", "_raises"}
    assert "register_step" in found["_registers"]
    assert "register_step" in found["_imports"]
    assert "its import fails: RuntimeError: no such tool" in found["_raises"]
    # A module that ends the process takes no other's answer with it, and
    # the modules already answered for are not asked again.
    assert "its import ends the process: exit 3" in found["_dies"]
    assert len(started) == 3
