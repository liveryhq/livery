"""The API reference's docstring step: every export the reference publishes has one."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from livery.extensions.mkdocstrings._docstrings import (
    assignment_docstrings,
    docstrings_run,
    undocumented_exports,
)
from livery.footman import Failed
from livery.workshop import Package, PhaseContext
from livery.workshop import _steps as registry
from livery.workshop._sdk_host import bind_workshop_host, invoke_step_body
from livery.workshop._steps import steps_by_name


@pytest.fixture(autouse=True)
def registered(tmp_path: Path) -> Iterator[None]:
    """The reference's steps registered, as the mount registers a listed one's."""
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    found = declaration("mkdocstrings")
    assert found is not None
    register_declared("mkdocstrings", found.additions)
    try:
        with bind_workshop_host(tmp_path, extension="mkdocstrings"):
            yield
    finally:
        registry.restore(state)


def _member(root: Path, init: str, *, name: str = "thing") -> Path:
    member = root / "packages" / name
    package = member / "src" / "acme" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(init)
    return member


def _package(member: Path, *extensions: str) -> Package:
    """*member* as a package listing *extensions*, python when none is named."""
    return Package(
        directory=member,
        path=f"packages/{member.name}",
        name=f"acme-{member.name}",
        depends=(),
        extensions=extensions or ("python",),
    )


def test_an_undocumented_assignment_is_seen_as_such(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "mod.py").write_text(
        'A: int = 1\n"""Documented."""\n\nB = 2\n"""Also documented."""\n\nC = 3\n'
    )
    assert assignment_docstrings(src) == {"A", "B"}


def test_a_string_under_a_statement_that_binds_no_name_documents_nothing(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "mod.py").write_text(
        'import os\n"""Under an import."""\n\n'
        'os.sep: str = "/"\n"""Under an attribute."""\n\n'
        'os.name = "posix"\n"""Under another attribute."""\n'
    )
    assert assignment_docstrings(src) == set()


def test_an_undocumented_export_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    member = _member(
        tmp_path,
        '__all__ = ["documented", "bare", "ALIAS"]\n\n'
        'ALIAS = int\n"""An alias, documented under its assignment."""\n\n\n'
        'def documented() -> None:\n    """Say something."""\n\n\n'
        "def bare() -> None:\n    pass\n",
    )
    monkeypatch.setenv("PYTHONPATH", str(member / "src"))
    assert undocumented_exports(tmp_path, [member]) == ["acme.thing.bare"]
    package = _package(member)
    ctx = PhaseContext(root=tmp_path, packages=(package,))
    rec = steps_by_name()["lint.docstrings"]
    with pytest.raises(Failed, match=r"exports without a docstring: acme\.thing\.bare"):
        invoke_step_body(ctx, rec, docstrings_run)
    # A scoped gate judges its subset alone.
    invoke_step_body(
        PhaseContext(root=tmp_path, packages=(package,), subset=()),
        rec,
        docstrings_run,
    )


def test_an_undocumented_export_of_each_root_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A wheel shipping a second root, a package under a namespace beside
    # the first, publishes the second's exports as well.
    member = _member(
        tmp_path, '__all__ = ["bare"]\n\n\ndef bare() -> None:\n    pass\n'
    )
    second = member / "src" / "acme" / "extensions" / "site"
    second.mkdir(parents=True)
    (second / "__init__.py").write_text(
        '__all__ = ["bare", "documented"]\n\n\n'
        'def documented() -> None:\n    """Say something."""\n\n\n'
        "def bare() -> None:\n    pass\n"
    )
    # A package under a root is that root's, never a root of its own.
    (member / "src" / "acme" / "thing" / "sub").mkdir()
    (member / "src" / "acme" / "thing" / "sub" / "__init__.py").write_text(
        '__all__ = ["bare"]\n\n\ndef bare() -> None:\n    pass\n'
    )
    monkeypatch.setenv("PYTHONPATH", str(member / "src"))
    assert undocumented_exports(tmp_path, [member]) == [
        "acme.thing.bare",
        "acme.extensions.site.bare",
    ]


def test_a_member_that_does_not_import_refuses_naming_the_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    member = _member(tmp_path, "raise RuntimeError('no import here')\n")
    monkeypatch.setenv("PYTHONPATH", str(member / "src"))
    with pytest.raises(Failed, match="no import here"):
        undocumented_exports(tmp_path, [member])


def test_a_member_that_is_not_installed_is_named_and_passed_over(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    member = _member(
        tmp_path, '__all__ = ["bare"]\n\n\ndef bare() -> None:\n    pass\n'
    )
    assert undocumented_exports(tmp_path, [member]) == []
    assert "acme.thing skips (not installed;" in capsys.readouterr().out


def test_a_member_without_a_package_is_passed_over(tmp_path: Path) -> None:
    member = tmp_path / "packages" / "native"
    (member / "src").mkdir(parents=True)
    (member / "src" / "geometry.cpp").write_text("int x;\n")
    assert undocumented_exports(tmp_path, [member]) == []


def test_a_member_without_a_source_tree_is_passed_over(tmp_path: Path) -> None:
    member = tmp_path / "packages" / "docs-only"
    (member / "docs").mkdir(parents=True)
    assert undocumented_exports(tmp_path, [member]) == []


def test_a_package_of_another_language_is_never_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A C++ package's set holds no python, so the step names it and
    # leaves it out; its python-shaped source is never imported.
    member = _member(tmp_path, "raise RuntimeError('imported')\n", name="native")
    monkeypatch.setenv("PYTHONPATH", str(member / "src"))
    invoke_step_body(
        PhaseContext(root=tmp_path, packages=(_package(member, "cmake", "conan"),)),
        steps_by_name()["lint.docstrings"],
        docstrings_run,
    )
    assert (
        "lint.docstrings: packages/native skips (not a python package)"
        in capsys.readouterr().out
    )


def test_the_steps_are_the_reference_s() -> None:
    registered = steps_by_name()
    for name in ("docs.mkdocstrings", "lint.docrefs", "lint.docstrings"):
        assert registered[name].extension == "mkdocstrings"
    assert registered["docs.mkdocstrings"].scope == "package"
    assert registered["docs.mkdocstrings"].extensions == ("python",)
    assert registered["lint.docstrings"].extensions == ("python",)
    assert registered["lint.docrefs"].platform_independent is True
    assert registered["lint.docstrings"].platform_independent is True


def test_unbuilt_native_submodule_with_stub_or_skip_native_is_passed_over(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Missing compiled submodules skip with a sibling .pyi or skip-native flag."""
    member = _member(
        tmp_path,
        "from acme.thing._native import add\n\n__all__ = ['add']\n",
    )
    monkeypatch.setenv("PYTHONPATH", str(member / "src"))

    # Without .pyi or WORKSHOP_SKIP_NATIVE_SYNC=1, a broken import still fails loudly.
    monkeypatch.delenv("WORKSHOP_SKIP_NATIVE_SYNC", raising=False)
    with pytest.raises(Failed, match=r"acme\.thing\._native"):
        undocumented_exports(tmp_path, [member])

    # With WORKSHOP_SKIP_NATIVE_SYNC=1, the missing native submodule skips cleanly.
    monkeypatch.setenv("WORKSHOP_SKIP_NATIVE_SYNC", "1")
    assert undocumented_exports(tmp_path, [member]) == []
    assert "acme.thing skips (not installed;" in capsys.readouterr().out

    # With a committed _native.pyi stub, clean check skips before editable rebuild.
    monkeypatch.delenv("WORKSHOP_SKIP_NATIVE_SYNC", raising=False)
    (member / "src" / "acme" / "thing" / "_native.pyi").write_text(
        "def add(a: int, b: int) -> int: ...\n",
        encoding="utf-8",
    )
    assert undocumented_exports(tmp_path, [member]) == []
    assert "acme.thing skips (not installed;" in capsys.readouterr().out
