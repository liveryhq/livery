"""The isolated legs, run for real in an environment of their own.

Its interpreter's reads are out of the observer's sight. Such a file runs on
every change to anything the python extension depends on, so this one holds no
other test.
"""

from __future__ import annotations

from pathlib import Path

from extensions_python_host import (
    _bind_python_sdk_host as _bind_python_sdk_host,
)
from extensions_python_workspace import two_members  # noqa: F401
from livery.workshop import discover_packages


def test_the_isolated_legs_run_for_real_on_a_dependency_free_member(
    workspace: Path,
) -> None:
    # The one unmocked validation: uv build, two fresh venvs, the
    # installed copy's tests. Everything else in this suite may stub
    # it because this proves the machinery.
    root = workspace
    member = root / "packages" / "core"
    (member / "pyproject.toml").write_text(
        '[project]\nname = "livery-core"\nversion = "0.2.0"\n'
        'requires-python = ">=3.11"\ndependencies = []\n'
        "[build-system]\n"
        'requires = ["uv_build>=0.7"]\nbuild-backend = "uv_build"\n'
        "[tool.uv.build-backend]\n"
        'module-name = "livery.core"\nnamespace = true\n'
    )
    tests = member / "tests"
    tests.mkdir()
    (tests / "test_installed.py").write_text(
        "from livery.core import answer\n\n\n"
        "def test_answer() -> None:\n    assert answer() == 42\n"
    )
    (member / "src" / "livery" / "core" / "answer.py").write_text(
        "def answer() -> int:\n    return 42\n"
    )
    (member / "src" / "livery" / "core" / "__init__.py").write_text(
        'from livery.core.answer import answer\n\n__all__ = ["answer"]\n'
        '__version__ = "0.2.0"\n'
    )
    from livery.extensions.python import _backend
    from livery.extensions.workflow._release_driver import MemberPlan, validate_member

    packages = {p.directory.name: p for p in discover_packages(root)}
    plan = MemberPlan(packages["core"], "0.2.0")

    _backend.build(plan.package, root)
    validate_member(root, plan, (member / "dist",))
    assert list((member / "dist").glob("*.whl"))
