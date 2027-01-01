"""Tests for the ``lint.toml-reads`` rule routing TOML reads through the gateway."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from extensions_python_host import (
    _bind_python_sdk_host as _bind_python_sdk_host,
)
from extensions_python_host import (
    run_step,
)
from livery.extensions.python import _toml_reads
from livery.extensions.python._parse import ParsedModule
from livery.footman import Failed
from livery.workshop import (
    PhaseContext,
    discover_packages,
)


def test_tomllib_import_lines_flags_import_and_from_import_spellings() -> None:
    """Both ``import tomllib`` and ``from tomllib import ...`` are detected."""
    source = """
import os
import tomllib
import sys, tomllib as _toml
from pathlib import Path
from tomllib import TOMLDecodeError, loads
from . import tomllib as local_helper
"""
    assert _toml_reads.tomllib_import_lines(ast.parse(source)) == [3, 4, 6]
    assert _toml_reads.tomllib_import_lines(ast.parse("import json\n")) == []


def test_problems_scopes_to_workshop_extensions_and_root_tasks() -> None:
    """Gateway, audited bootstrap, lower stdlib layers, and tests are exempt."""

    def _mod(
        dotted: str, source: str, *, area: str = "src", rel: str | None = None
    ) -> ParsedModule:
        relative = rel or f"src/{dotted.replace('.', '/')}.py"
        return ParsedModule(
            package=None,
            path=Path(relative),
            relative=relative,
            area=area,
            dotted=dotted,
            tree=ast.parse(source),
        )

    gateway = _mod("livery.workshop_sdk._toml_files", "import tomllib\n")
    audited_bootstrap = _mod(
        "livery.extensions.pytest._layout",
        "import sys, tomllib\nsys.audit('livery.piece.begin', 'x')\n",
    )
    unaudited_bootstrap = _mod(
        "livery.extensions.pytest._layout",
        "import tomllib\n",
    )
    lower_footman = _mod("livery.footman._config", "import tomllib\n")
    lower_toolroom = _mod("livery.toolroom._table", "import tomllib\n")
    test_area = _mod("livery.workshop.tests.test_x", "import tomllib\n", area="tests")
    clean_workshop = _mod(
        "livery.workshop._contract",
        "from livery.workshop_sdk import open_toml\n",
    )
    bad_workshop = _mod("livery.workshop._bad", "import tomllib\n")
    bad_workshop_root = _mod("livery.workshop", "from tomllib import loads\n")
    bad_sdk = _mod("livery.workshop_sdk._bad", "import tomllib\n")
    bad_guard = _mod("livery.workshop_guard._bad", "import tomllib\n")
    bad_ext = _mod(
        "livery.extensions.docs._bad",
        "import tomllib\nfrom tomllib import TOMLDecodeError\n",
    )
    bad_tasks = _mod("", "import tomllib\n", area="root", rel="tasks.py")

    assert (
        _toml_reads.problems(
            (
                gateway,
                audited_bootstrap,
                lower_footman,
                lower_toolroom,
                test_area,
                clean_workshop,
            )
        )
        == []
    )
    flagged = _toml_reads.problems(
        (
            unaudited_bootstrap,
            bad_workshop,
            bad_workshop_root,
            bad_guard,
            bad_sdk,
            bad_ext,
            bad_tasks,
        )
    )
    assert len(flagged) == 8
    assert "livery/extensions/pytest/_layout.py:1" in flagged[0]
    assert "livery/workshop/_bad.py:1" in flagged[1]
    assert "livery/workshop.py:1" in flagged[2]
    assert "livery/workshop_guard/_bad.py:1" in flagged[3]
    assert "livery/workshop_sdk/_bad.py:1" in flagged[4]
    assert "livery/extensions/docs/_bad.py:1" in flagged[5]
    assert "livery/extensions/docs/_bad.py:2" in flagged[6]
    assert "tasks.py:1" in flagged[7]


def test_toml_reads_step_refuses_violation_and_passes_when_clean(
    tmp_path: Path,
) -> None:
    """``lint.toml-reads`` fails on ``tomllib`` in extension ``src`` or ``tasks.py``."""
    root = tmp_path / "ws"
    pkg = root / "packages" / "ext"
    (pkg / "src" / "livery" / "extensions" / "demo").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n',
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "livery-ext-demo"\n',
        encoding="utf-8",
    )
    mod_file = pkg / "src" / "livery" / "extensions" / "demo" / "_mod.py"
    mod_file.write_text("import tomllib\n", encoding="utf-8")
    (pkg / "tests" / "test_mod.py").write_text("import tomllib\n", encoding="utf-8")

    from livery.workshop import _steps
    from livery.workshop._extensions import installed_declaration, register_declared

    packages = discover_packages(root)
    declared = installed_declaration("python")
    assert declared is not None
    state = _steps.snapshot()
    try:
        _steps.restore(_steps.snapshot(initial=True))
        assert register_declared("python", declared.additions)
        ctx = PhaseContext(root=root, packages=packages, step="lint.toml-reads")
        with pytest.raises(Failed, match="toml-reads rule"):
            run_step(ctx, _toml_reads.toml_reads)

        mod_file.write_text(
            "from livery.workshop_sdk import open_toml\n",
            encoding="utf-8",
        )
        run_step(ctx, _toml_reads.toml_reads)

        (root / "tasks.py").write_text("import tomllib\n", encoding="utf-8")
        with pytest.raises(Failed, match=r"tasks\.py:1"):
            run_step(ctx, _toml_reads.toml_reads)
    finally:
        _steps.restore(state)
