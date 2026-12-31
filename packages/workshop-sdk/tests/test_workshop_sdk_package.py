"""Public API surface, lazy loading, docstrings, and stdlib-only import invariants."""

from __future__ import annotations

import ast
import importlib
import importlib.metadata
import itertools
import sys
from pathlib import Path

import pytest

import livery.workshop_sdk as sdk
import livery.workshop_sdk.testing as sdk_testing

PACKAGE_ROOT = Path(sdk.__file__).resolve().parent

_FORBIDDEN_LIVERY_PREFIXES: tuple[str, ...] = (
    "livery.workshop.",
    "livery.strongroom",
    "livery.forge",
    "livery.git",
    "livery.ci",
    "livery.toolroom",
    "livery.tools",
    "livery.footman",
    "livery.extensions",
)


def test_livery_namespace_has_no_init_file() -> None:
    assert not (PACKAGE_ROOT.parent / "__init__.py").exists()


def test_every_non_init_module_is_underscore_named() -> None:
    for module in sorted(PACKAGE_ROOT.rglob("*.py"), key=lambda p: p.as_posix()):
        if module.name != "__init__.py":
            assert module.name.startswith("_"), (
                f"{module.name} must be private and re-exported through __init__.py"
            )


def test_public_surface_resolves_lazily_and_rejects_unknown() -> None:
    mod = importlib.import_module("livery.workshop_sdk")
    ns = vars(mod)
    saved_ver = ns.pop("__version__", None)
    saved_err = ns.pop("SdkError", None)
    saved_pkg = ns.pop("testing", None)
    try:
        assert mod.__version__ == importlib.metadata.version("livery-workshop-sdk")
        assert "SdkError" not in ns
        assert mod.SdkError is not None
        assert "SdkError" in ns
        assert mod.testing is sdk_testing
        assert "testing" in ns
    finally:
        if saved_ver is not None:
            ns["__version__"] = saved_ver
        if saved_err is not None:
            ns["SdkError"] = saved_err
        if saved_pkg is not None:
            ns["testing"] = saved_pkg

    assert sorted(set(sdk.__all__)) == sorted(sdk.__all__)
    for name in sdk.__all__:
        assert getattr(sdk, name) is not None, name

    unknown = "no_such_symbol"
    with pytest.raises(AttributeError, match="has no attribute 'no_such_symbol'"):
        getattr(sdk, unknown)


def test_testing_surface_is_declared() -> None:
    assert sdk_testing.__all__ == ["ExecHandler", "MemoryHost"]
    for name in sdk_testing.__all__:
        assert getattr(sdk_testing, name) is not None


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

    for module in (sdk, sdk_testing):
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
                    assert alias.name != "livery.workshop", path.name
                    assert not alias.name.startswith(_FORBIDDEN_LIVERY_PREFIXES), (
                        f"{path.name} imports forbidden module {alias.name!r}"
                    )
                    top = alias.name.split(".")[0]
                    assert top in stdlib or alias.name.startswith(
                        "livery.workshop_sdk"
                    ), f"{path.name} imports non-stdlib module {alias.name!r}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module != "livery.workshop", path.name
                assert not node.module.startswith(_FORBIDDEN_LIVERY_PREFIXES), (
                    f"{path.name} imports forbidden module {node.module!r}"
                )
                top = node.module.split(".")[0]
                if top == "livery":
                    assert node.module.startswith("livery.workshop_sdk"), (
                        f"{path.name} imports outside SDK: {node.module!r}"
                    )
                else:
                    assert top in stdlib, (
                        f"{path.name} imports non-stdlib module {node.module!r}"
                    )
    assert importlib.import_module("livery.workshop_sdk") is sdk
