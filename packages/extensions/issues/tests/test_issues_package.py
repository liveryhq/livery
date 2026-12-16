"""The package imports, carries its version, pins its surface, and conforms."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

import pytest

import livery.extensions.issues as package
from livery.workshop import _extensions as extensions
from livery.workshop import _steps as registry
from livery.workshop import _triggers as points
from livery.workshop.testing import CLAUSES, Clause, Subject

#: The package whose extension.toml the conformance clauses judge.
PACKAGE = "livery.extensions.issues"

#: Minimal workspace contract for extension mounting tests.
CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
)


def _workspace(root: Path, ext_list: str, extra: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT + f"extensions = {ext_list}\n" + extra,
        encoding="utf-8",
    )
    return root


@contextlib.contextmanager
def _mounted(root: Path) -> Iterator[tuple[str, ...]]:
    from livery.footman import _registry as footman_registry

    held = (registry.snapshot(), points.snapshot(), extensions.snapshot())
    try:
        with footman_registry.capture():
            names = extensions.mount_extensions(root)
        yield names
    finally:
        registry.restore(held[0])
        points.restore(held[1])
        extensions.restore(held[2])


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-extensions-issues")
    with pytest.raises(AttributeError, match="no attribute"):
        _ = package.__getattr__("nonexistent_symbol")


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {
        "__version__",
        "assignee_limit",
        "branch_issue",
        "branch_name",
        "parse_ref",
        "resolve_closes",
        "with_closes",
        "worktree_path",
    }


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_issues_conforms(
    clause: Clause, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path / "ws", '["issues"]')
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    with _mounted(root):
        subject = Subject(PACKAGE)
        assert clause.judge(subject) == []
