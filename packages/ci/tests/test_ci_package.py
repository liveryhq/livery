"""Public API surface, stdlib-only imports, and zero-vocabulary invariants."""

from __future__ import annotations

import ast
import importlib
import importlib.metadata
import itertools
import re
import sys
from pathlib import Path

import pytest

import livery.ci
import livery.ci.testing

PACKAGE_ROOT = Path(livery.ci.__file__).resolve().parent
SRC_ROOT = PACKAGE_ROOT.parent.parent

_FORBIDDEN_TERMS: tuple[str, ...] = (
    "workshop",
    "footman",
    "toolroom",
    "setup.sh",
    "conan",
    "zensical",
)
_FORBIDDEN_WORD_FM = re.compile(r"\bfm\b", re.IGNORECASE)


def test_livery_namespace_has_no_init_file() -> None:
    assert not (PACKAGE_ROOT.parent / "__init__.py").exists()


def test_every_non_init_module_is_underscore_named() -> None:
    for module in sorted(PACKAGE_ROOT.rglob("*.py"), key=lambda p: p.as_posix()):
        if module.name != "__init__.py":
            assert module.name.startswith("_"), (
                f"{module.name} is public by name: modules must be private"
                " and re-exported from __init__.py"
            )


def test_public_surface_resolves_lazily_and_rejects_unknown() -> None:
    assert isinstance(livery.ci.__version__, str)
    assert livery.ci.__version__
    try:
        installed = importlib.metadata.version("livery-ci")
    except importlib.metadata.PackageNotFoundError:
        installed = ""
    if installed:
        assert livery.ci.__version__ == installed

    assert sorted(set(livery.ci.__all__)) == sorted(livery.ci.__all__)
    for name in livery.ci.__all__:
        obj = getattr(livery.ci, name)
        assert obj is not None, name

    with pytest.raises(AttributeError, match="has no attribute 'no_such_symbol'"):
        _ = livery.ci.no_such_symbol


def test_testing_surface_is_declared() -> None:
    assert livery.ci.testing.__all__ == [
        "CheckResult",
        "ConformanceReport",
        "run_backend_conformance",
    ]
    for name in livery.ci.testing.__all__:
        assert getattr(livery.ci.testing, name) is not None


def test_every_exported_symbol_has_docstring() -> None:
    documented: set[str] = set()
    for path in sorted(PACKAGE_ROOT.rglob("*.py"), key=lambda p: p.as_posix()):
        body = ast.parse(path.read_text("utf-8")).body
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
                for target in first.targets:
                    if isinstance(target, ast.Name):
                        documented.add(target.id)

    for module in (livery.ci, livery.ci.testing):
        for name in module.__all__:
            if name in documented:
                continue
            doc = getattr(getattr(module, name), "__doc__", None) or ""
            assert doc.strip(), f"missing docstring on {module.__name__}.{name}"


def test_stdlib_only_imports_in_src() -> None:
    stdlib = sys.stdlib_module_names
    for path in sorted(PACKAGE_ROOT.rglob("*.py"), key=lambda p: p.as_posix()):
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib or top == "livery", (
                        f"{path.name} imports non-stdlib module {alias.name!r}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top == "livery":
                    assert node.module.startswith("livery.ci"), (
                        f"{path.name} imports outside livery.ci: {node.module!r}"
                    )
                else:
                    assert top in stdlib, (
                        f"{path.name} imports non-stdlib module {node.module!r}"
                    )


def test_zero_forbidden_ecosystem_vocabulary_in_src() -> None:
    for path in sorted(PACKAGE_ROOT.rglob("*.py"), key=lambda p: p.as_posix()):
        text = path.read_text("utf-8")
        lowered = text.lower()
        for term in _FORBIDDEN_TERMS:
            assert term not in lowered, (
                f"forbidden vocabulary {term!r} found in {path.relative_to(SRC_ROOT)}"
            )
        assert not _FORBIDDEN_WORD_FM.search(text), (
            f"forbidden runner token 'fm' found in {path.relative_to(SRC_ROOT)}"
        )


def test_lazy_import_fresh_module_cache() -> None:
    mod = importlib.import_module("livery.ci")
    # Remove cached attributes to verify __getattr__ repopulates both exports
    # and subpackages cleanly.
    saved_err = mod.__dict__.pop("CIError", None)
    saved_pkg = mod.__dict__.pop("testing", None)
    try:
        assert mod.CIError is not None
        assert "CIError" in mod.__dict__
        assert mod.testing is not None
        assert "testing" in mod.__dict__
    finally:
        if saved_err is not None:
            mod.__dict__["CIError"] = saved_err
        if saved_pkg is not None:
            mod.__dict__["testing"] = saved_pkg
