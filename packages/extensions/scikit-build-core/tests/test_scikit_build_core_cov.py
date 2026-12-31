"""Additional branch-coverage tests for livery-extensions-scikit-build-core."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.extensions.scikit.build.core import _build, _ci, _editable, _tasks
from livery.footman import Failed
from livery.workshop import Edge, Package, discover_packages
from livery.workshop._sdk_host import bind_workshop_host
from livery.workshop_sdk import ExecResult, StepInput, bind_host
from livery.workshop_sdk.testing import MemoryHost


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_dependency_closure_deduplicates_diamond_and_ignores_missing_edges(
    tmp_path: Path,
) -> None:
    """Diamond dependencies and unknown dependency edges do not duplicate or fail."""
    root = tmp_path / "ws"
    _write(
        root / "workshop.toml",
        '[workspace]\nname = "demo"\nextensions = ["python", "scikit-build-core"]\n',
    )
    _write(
        root / "packages" / "mid" / "workshop.toml",
        '[[depends]]\npath = "packages/base"\nkind = "runtime"\nfloor = "0.1.0"\n',
    )
    _write(
        root / "packages" / "top" / "workshop.toml",
        '[[depends]]\npath = "packages/mid"\nkind = "runtime"\nfloor = "0.1.0"\n\n'
        '[[depends]]\npath = "packages/base"\nkind = "runtime"\nfloor = "0.1.0"\n',
    )

    for slug in ("base", "mid", "top"):
        _write(
            root / "packages" / slug / "pyproject.toml",
            f'[project]\nname = "demo-{slug}"\nversion = "0.1.0"\n',
        )

    by_path = {pkg.path: pkg for pkg in discover_packages(root)}
    top = by_path["packages/top"]

    with bind_workshop_host(root, extension="scikit-build-core"):
        # Diamond dependency: top -> mid -> base AND top -> base visits base twice.
        closure = _editable.dependency_closure(root, top)
        assert [pkg.path for pkg in closure] == [
            "packages/top",
            "packages/base",
            "packages/mid",
        ]

        # Unknown and test-only edges are skipped cleanly.
        with_missing = Package(
            directory=top.directory,
            path=top.path,
            name=top.name,
            depends=(
                *top.depends,
                Edge(path="packages/nonexistent", kind="runtime", floor="0.1.0"),
                Edge(path="packages/base", kind="test", floor="0.1.0"),
            ),
            extensions=top.extensions,
        )
        assert [
            pkg.path for pkg in _editable.dependency_closure(root, with_missing)
        ] == [
            "packages/top",
            "packages/base",
            "packages/mid",
        ]
        assert _editable._auto_rebuild_enabled(top) is True
        assert (
            _editable.ensure_fresh(StepInput(target="packages/top")).status == "skipped"
        )
        assert _build.build(StepInput(target="packages/top")).status == "skipped"
        (provider_fn,) = _editable.extra_test_reads_provider(root)

    # Invoking extra_test_reads outside bind_workshop_host restores captured context.
    assert provider_fn(root, top) == ()

    assert _tasks.workspace_root(tmp_path) is None
    assert _tasks.workspace_root(root) == root

    fail_git_host = MemoryHost(
        exec_handler=lambda _req: ExecResult(128, stderr=b"not a git repo")
    )
    with bind_host(fail_git_host), pytest.raises(Failed, match="git rev-parse HEAD"):
        _ci.host_build(root)

    skip_plan_host = MemoryHost(
        exec_handler=lambda _req: ExecResult(0, stdout=b"123456\n"),
        answers={
            ("workshop.release-plan:123456", "."): [
                {"package": {"path": "packages/pure", "name": "pure"}, "version": "0.1"}
            ],
            ("job-built-members", "."): {},
        },
    )
    with bind_host(skip_plan_host):
        _ci.host_build(root)
