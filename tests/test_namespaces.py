"""This repository's roots: each holds its public names in its __init__.py.

Our convention, not the workshop's: every distribution root with public
names is a regular package whose __init__.py declares them, imports
what need not load under TYPE_CHECKING and serves it on first use. The
shared namespaces, livery and livery.extensions, carry
no __init__.py, nor does a root with no public names, as most
extensions' are: the workshop mounts an extension through its entry
point, and only an extension that requires another imports it, through
the names its entry module declares. A public package under a root
keeps its own path and its root declares it, and testing is a name no
module takes anywhere but directly under a root.

Each package's own test suite pins its exact exported names, so a
public-surface edit updates one file; this suite enforces the
cross-workspace structural invariants across every root.
"""

from __future__ import annotations

import ast
import importlib
import json
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: Where each root lives.
SOURCES = {
    "livery.cbor": "packages/python/cbor/src/livery/cbor",
    "livery.ci": "packages/ci/src/livery/ci",
    "livery.footman": "packages/footman/src/livery/footman",
    "livery.forge": "packages/forge/src/livery/forge",
    "livery.git": "packages/git/src/livery/git",
    "livery.os": "packages/python/os/src/livery/os",
    "livery.strongroom": "packages/strongroom/src/livery/strongroom",
    "livery.strongroom_rust": "packages/python/strongroom/src/livery/strongroom_rust",
    "livery.workshop": "packages/workshop/src/livery/workshop",
    "livery.workshop_sdk": "packages/workshop-sdk/src/livery/workshop_sdk",
    "livery.toolroom": "packages/toolroom/src/livery/toolroom",
    "livery.toolroom_registry": (
        "packages/toolroom-registry/src/livery/toolroom_registry"
    ),
    "livery.tools": "packages/tools/src/livery/tools",
    "livery.extensions.docs": "packages/extensions/docs/src/livery/extensions/docs",
    "livery.extensions.python": (
        "packages/extensions/python/src/livery/extensions/python"
    ),
    "livery.extensions.conan": "packages/extensions/conan/src/livery/extensions/conan",
}

#: The roots with no public names: a namespace with no __init__.py,
#: reached through an entry point alone.
BARE = {
    "livery.extensions.basedpyright": (
        "packages/extensions/basedpyright/src/livery/extensions/basedpyright"
    ),
    "livery.extensions.ruff": "packages/extensions/ruff/src/livery/extensions/ruff",
}

#: The shared namespaces under a member's src directory.
NAMESPACES = ("livery", "livery/extensions")

#: The names a module takes only directly under a root.
RESERVED = ("testing",)

#: The private modules importing a root loads, beyond the root itself:
#: what its entry module needs at runtime. The handles bind the result
#: types for real and build the colour table at import.
EAGER = {
    "livery.cbor": [
        "livery.cbor._errors",
        "livery.cbor._native",
    ],
    "livery.os": [
        "livery.os._errors",
        "livery.os._native",
    ],
    "livery.strongroom_rust": [
        "livery.strongroom_rust._errors",
        "livery.strongroom_rust._native",
        "livery.strongroom_rust._protocols",
        "livery.strongroom_rust._types",
    ],
    "livery.tools": [
        "livery.tools._colordata",
        "livery.tools._host",
    ],
}


def test_every_roots_declared_all_is_non_empty_and_unique() -> None:
    for root in SOURCES:
        module = importlib.import_module(root)
        declared = getattr(module, "__all__", None)
        if declared is None:
            continue
        assert declared, f"{root}: __all__ is empty"
        assert len(declared) == len(set(declared)), (
            f"{root}: duplicate names in __all__"
        )


def test_every_root_with_public_names_is_a_package_and_every_namespace_is_not() -> None:
    problems: list[str] = []
    roots = {ROOT / path for path in SOURCES.values()}
    for directory in sorted(roots):
        if not (directory / "__init__.py").is_file():
            problems.append(f"{directory}: a root declares its names in __init__.py")
    # A member at either depth: packages/<name>/ or packages/<group>/<name>/.
    for src in sorted([*ROOT.glob("packages/*/src"), *ROOT.glob("packages/*/*/src")]):
        for namespace in NAMESPACES:
            if (src / namespace / "__init__.py").exists():
                problems.append(
                    f"{src / namespace}: a namespace carries no __init__.py"
                )
        for path in sorted(src.rglob("*")):
            if "__pycache__" in path.parts or path.stem not in RESERVED:
                continue
            if path.parent not in roots:
                problems.append(f"{path.relative_to(ROOT)}: {path.stem} is reserved")
    assert problems == []


def test_importing_a_root_loads_only_what_its_entry_module_needs() -> None:
    # One fresh interpreter per root: what an earlier import loaded
    # would hide what this one loads.
    def loads(root: str) -> list[str]:
        script = (
            "import importlib, json, sys\n"
            "before = set(sys.modules)\n"
            f"importlib.import_module({root!r})\n"
            f"prefix = {root!r} + '.'\n"
            "print(json.dumps(sorted(m for m in set(sys.modules) - before"
            " if m.startswith(prefix))))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        found: list[str] = json.loads(result.stdout)
        return found

    with ThreadPoolExecutor(max_workers=4) as pool:
        loaded = dict(zip(SOURCES, pool.map(loads, SOURCES), strict=True))
    assert loaded == {root: EAGER.get(root, []) for root in SOURCES}


def _declared(root: str) -> set[str]:
    """The names a root declares: its `__all__`, else its stub's re-exports."""
    module = importlib.import_module(root)
    declared = getattr(module, "__all__", None)
    if declared is not None:
        return set(declared)
    stub = ROOT / SOURCES[root] / "__init__.pyi"
    return {
        alias.name
        for node in ast.walk(ast.parse(stub.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname == alias.name
    }


def test_every_public_module_under_a_root_is_declared_by_the_root() -> None:
    # typecomplete verifies what a root declares, so a module or package
    # directly under a root without a leading underscore is declared
    # there.
    problems: list[str] = []
    for root, path in SOURCES.items():
        declared = _declared(root)
        # A declaration the root cannot serve is a lie the checkers believe.
        module = importlib.import_module(root)
        for name in sorted(declared):
            getattr(module, name)
        for child in sorted((ROOT / path).iterdir()):
            if child.name.startswith(("_", ".")):
                continue
            if child.is_dir():
                if not any(child.glob("*.py")):
                    continue  # data, never a module
                name = child.name
            elif child.suffix == ".py":
                name = child.stem
            else:
                continue
            if name not in declared:
                problems.append(f"{root}.{name}: public, and {root} declares no {name}")
    assert problems == []


def test_a_wheel_whose_roots_all_have_entry_modules_lets_none_lose_it() -> None:
    # Without the namespace flag, uv build refuses a module name that has
    # no __init__.py, so no root ships having lost its entry module. A
    # wheel that also ships a root with no public names, as the
    # workshop's ships the cpp extension, needs the flag for it.
    problems: list[str] = []
    members = [*ROOT.glob("packages/*/pyproject.toml")]
    members += ROOT.glob("packages/*/*/pyproject.toml")
    for pyproject in sorted(members):
        backend = (
            tomllib.loads(pyproject.read_text("utf-8"))
            .get("tool", {})
            .get("uv", {})
            .get("build-backend", {})
        )
        names = backend.get("module-name", [])
        names = [names] if isinstance(names, str) else list(names)
        if backend.get("namespace") and names and all(n in SOURCES for n in names):
            problems.append(
                f"{pyproject.relative_to(ROOT)}: namespace = true lets a root ship"
                " without its __init__.py"
            )
    assert problems == []


def test_a_root_with_no_public_names_has_no_init() -> None:
    problems = [
        f"{path}: __init__.py in a root with no public names"
        for path in BARE.values()
        if (ROOT / path / "__init__.py").exists()
    ]
    assert problems == []
    assert all((ROOT / path).is_dir() for path in BARE.values())


#: All 13 config-only zero-LOC extensions: extension.toml + content/ only.
CONFIG_ONLY_EXTENSIONS = (
    "basedpyright",
    "clang-format",
    "clang-tidy",
    "clippy",
    "launchers",
    "mypy",
    "pages",
    "pyrefly",
    "ruff",
    "rumdl",
    "rustfmt",
    "ty",
    "typos",
)


def test_single_fragment_engine_and_thirteen_zero_loc_config_only_extensions() -> None:
    workshop_src = ROOT / "packages" / "workshop" / "src" / "livery" / "workshop"
    assert not (workshop_src / "_fragments.py").exists()
    for name in CONFIG_ONLY_EXTENSIONS:
        ext_dir = ROOT / "packages" / "extensions" / name
        assert ext_dir.is_dir(), name
        py_files = list((ext_dir / "src").rglob("*.py"))
        assert py_files == [], f"{name} still has Python files under src/: {py_files}"
        pyproject = tomllib.loads((ext_dir / "pyproject.toml").read_text("utf-8"))
        deps = [str(item) for item in pyproject["project"].get("dependencies", [])]
        forbidden = [
            dep
            for dep in deps
            if dep.startswith(
                ("livery-workshop", "livery-workshop-sdk", "livery-footman")
            )
        ]
        assert forbidden == [], f"{name} carries forbidden runtime deps: {forbidden}"


def test_lazy_export_monkeypatch_cleanup_prevents_xdist_poisoning() -> None:
    """Clearing leaked _EXPORTS entries prevents monkeypatch from poisoning __dict__."""
    import importlib.util

    import livery.workshop as ws

    spec = importlib.util.spec_from_file_location(
        "livery_root_conftest", ROOT / "conftest.py"
    )
    assert spec is not None and spec.loader is not None
    conftest_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest_mod)

    mp = pytest.MonkeyPatch()
    mp.setattr("livery.workshop._extensions.workspace_root", lambda start=None: None)
    mp.setattr("livery.workshop.workspace_root", lambda start=None: None)
    mp.undo()
    # Without cleanup, MonkeyPatch.undo() caches the poisoned lambda in ws.__dict__.
    assert "workspace_root" in vars(ws)
    conftest_mod.clear_leaked_lazy_exports()
    assert "workspace_root" not in vars(ws)
    assert (
        ws.workspace_root
        is importlib.import_module("livery.workshop._extensions").workspace_root
    )


def test_the_cleanup_runs_after_a_plugins_own_monkeypatch(
    pytester: pytest.Pytester,
) -> None:
    """A plugin's fixture that asks for monkeypatch first does not defeat it."""
    pytester.makeconftest(
        (ROOT / "conftest.py")
        .read_text(encoding="utf-8")
        .replace('pytest_plugins = ("pytester",)', 'pytest_plugins = ("earlier",)')
    )
    pytester.makepyfile(
        earlier=(
            "import pytest\n\n\n"
            "@pytest.fixture(autouse=True)\n"
            "def _asks_first(monkeypatch):\n"
            "    monkeypatch.setenv('EARLIER', '1')\n"
        ),
        test_order=(
            "import sys\n"
            "import types\n\n"
            "lazy = types.ModuleType('livery.lazy_fake')\n"
            "lazy._EXPORTS = {'served': 'elsewhere'}\n"
            "lazy.__getattr__ = lambda name: 'real'\n"
            "sys.modules['livery.lazy_fake'] = lazy\n\n\n"
            "def test_patches(monkeypatch):\n"
            "    monkeypatch.setattr(lazy, 'served', 'fake')\n"
            "    assert lazy.served == 'fake'\n\n\n"
            "def test_after():\n"
            "    assert 'served' not in vars(lazy)\n"
        ),
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=2)
