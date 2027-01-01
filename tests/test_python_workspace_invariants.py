"""Checkout-wide invariants for python packages in this repository."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from pathlib import Path

import pytest

from livery.extensions.python._declared import manifest, problems
from livery.extensions.python._parse import RuleContext
from livery.workshop import discover_packages
from livery.workshop._packages import discover_packages_cache
from livery.workshop._sdk_host import bind_workshop_host

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True, scope="module")
def _one_discovery() -> Generator[None]:
    """Discover this checkout's packages once: no test here changes them."""
    with discover_packages_cache():
        yield


@pytest.fixture(autouse=True)
def _bound_host() -> Iterator[None]:
    """Bind a host at this checkout, as a verb or a query of an extension has one."""
    with bind_workshop_host(ROOT):
        yield


def _in_this_checkout() -> None:
    """Skip the running test unless the extension runs from this checkout.

    The release train's isolated leg installs this distribution's wheel
    alone, beside no checkout's packages.
    """
    import livery.extensions.python

    here = Path(livery.extensions.python.__file__).resolve()
    if not here.is_relative_to(ROOT):
        pytest.skip("the test reads this checkout's packages")


def test_the_extension_answers_each_python_package_here_as_its_code_does() -> None:
    """Every package here holding python is answered as python's code reads it."""
    from livery.extensions.python import _backend
    from livery.extensions.rust import _manifest as _rust_manifest
    from livery.workshop._composition import extension_set
    from livery.workshop._queries import (
        CURRENT_VERSION,
        MODULE_ROOTS,
        PUBLIC_MODULES,
        REFERENCES,
        REQUIREMENTS,
        VERSION_FILES,
        answer,
    )

    _in_this_checkout()
    listing = [
        package
        for package in discover_packages(ROOT)
        if "python" in extension_set(package)
    ]
    assert listing, "no package here holds python"
    # REFERENCES parses every source under src/ and tests/; checking
    # parity on a representative sample exercises plugins, sibling
    # extras, and plain packages without parsing the entire repo twice
    # (test_every_package_here_passes still judges every package's src/).
    references_sample = frozenset(
        {"livery-forge", "livery-workshop", "livery-extensions-python"}
    )
    checked_references: set[str] = set()
    for package in listing:
        exts = extension_set(package)
        assert answer(package, CURRENT_VERSION) == _backend.current_version(package)
        expected_version_files = tuple(
            dict.fromkeys(
                (
                    *_backend.stamp_version(package).homes(),
                    *(_rust_manifest.version_files(package) if "rust" in exts else ()),
                )
            )
        )
        assert answer(package, VERSION_FILES) == expected_version_files
        requirements = answer(package, REQUIREMENTS)
        expected_requirements = {
            **_backend.declared_requirements(package),
            **(_rust_manifest.requirements(package) if "rust" in exts else {}),
        }
        assert dict(requirements) == expected_requirements
        assert answer(package, MODULE_ROOTS) == tuple(_backend.module_roots(package))
        assert answer(package, PUBLIC_MODULES) == tuple(
            _backend.public_modules(package)
        )
        if package.name in references_sample:
            assert answer(package, REFERENCES) == _backend.references(package)
            checked_references.add(package.name)
    assert checked_references == references_sample


def test_each_python_package_here_is_categorised_by_python_s_table() -> None:
    """The extension's table answers for every package here that holds python."""
    from livery.workshop._categories import category_of
    from livery.workshop._composition import extension_set

    _in_this_checkout()
    expected = {
        "src/livery/x/mod.py": "source",
        "tests/test_x.py": "test",
        "tests/x_test.py": "test",
        "tests/conftest.py": "test-support",
        "docs/index.md": "prose",
        "docs/examples/first.py": "example",
        "pyproject.toml": "configuration",
    }
    holding = [
        package
        for package in discover_packages(ROOT)
        if "python" in extension_set(package)
    ]
    assert holding
    for package in holding:
        found = {path: category_of(package, path).name for path in expected}
        assert found == expected, package.path
        assert category_of(package, "src/livery/x/mod.py").supplier == "python"


def test_forge_declares_no_runtime_dependency_and_its_sources_pass() -> None:
    """Forge's (and livery-ci's, when present) stdlib-only property, by general rule.

    Forge declares no runtime dependency, its optional extras are PyNaCl
    (``github-secrets``) and PyCA ``cryptography`` (``github-app``), each
    loaded lazily inside the function that needs it, and its dev plugin is
    a module the runner loads. ``livery-ci`` (``packages/ci``, once present)
    declares zero runtime dependencies and zero extras, importing stdlib only.
    """
    from livery.extensions.python._backend import RUNNER_DISTRIBUTION

    _in_this_checkout()
    packages = discover_packages(ROOT)
    (forge,) = [package for package in packages if package.name == "livery-forge"]
    declared = manifest(forge)
    assert declared.dependencies == frozenset()
    assert declared.extras["github-secrets"] == frozenset({"pynacl"})
    assert declared.extras["github-app"] == frozenset({"cryptography"})
    assert RUNNER_DISTRIBUTION in declared.loaded_by("livery.forge._dev")
    sources = frozenset(
        path.relative_to(ROOT).as_posix()
        for path in (forge.directory / "src").rglob("*.py")
    )
    assert problems(RuleContext(ROOT, packages, sources)) == []

    for ci in (package for package in packages if package.name == "livery-ci"):
        ci_declared = manifest(ci)
        assert ci_declared.dependencies == frozenset()
        assert ci_declared.extras == {}
        ci_sources = frozenset(
            path.relative_to(ROOT).as_posix()
            for path in (ci.directory / "src").rglob("*.py")
        )
        assert problems(RuleContext(ROOT, packages, ci_sources)) == []


def test_no_test_file_hardcodes_package_version_literal() -> None:
    """Tests must check ``__version__`` via ``importlib.metadata.version(...)``.

    Hardcoding ``__version__ == "0.0.1"`` passes normal CI but breaks the
    release train's isolated wheel validation as soon as a package bumps.
    """
    import re

    _in_this_checkout()
    pattern = re.compile(r"""\.__version__\s*==\s*["']\d+\.""")
    offenders: list[str] = []
    roots = [
        *(ROOT / "packages").glob("**/tests"),
        ROOT / "tests",
    ]
    for test_dir in sorted(roots):
        if not test_dir.is_dir():
            continue
        for path in sorted(test_dir.rglob("*.py")):
            text = path.read_text("utf-8", errors="replace")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    rel = path.relative_to(ROOT).as_posix()
                    offenders.append(f"{rel}:{lineno}: {line.strip()}")
    assert not offenders, (
        "Hardcoded __version__ literal breaks version-bumped release validation;"
        " use importlib.metadata.version(...) instead:\n" + "\n".join(offenders)
    )


def test_every_package_here_passes() -> None:
    _in_this_checkout()
    assert problems(RuleContext(ROOT, discover_packages(ROOT))) == []
