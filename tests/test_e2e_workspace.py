"""Workspace-wide e2e stack invariants reading this checkout's contracts."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.workshop import _extensions
from livery.workshop_e2e import _e2e

ROOT = Path(__file__).resolve().parents[1]


def test_a_workspace_listing_coverage_without_docs_mounts(tmp_path: Path) -> None:
    import livery.workshop
    from livery.footman import _registry as registry

    if not Path(livery.workshop.__file__).resolve().is_relative_to(ROOT):
        pytest.skip("the plain pass's stack names extensions this checkout installs")
    stack = _e2e.loop_stack()
    assert "coverage" in stack and "docs" not in stack
    listed = "[" + ", ".join(f'"{name}"' for name in stack) + "]"
    (tmp_path / "workshop.toml").write_text(
        f'[workspace]\nname = "demo"\nextensions = {listed}\n',
        encoding="utf-8",
    )
    assert _extensions.dormancy(tmp_path) == {}
    assert _extensions.resolved_targets(tmp_path)["coverage"] == ("python",)
    with registry.capture():
        assert _extensions.mount_extensions(tmp_path) == _extensions.installed_set(
            tmp_path
        )
    assert set(stack) < set(_extensions.installed_set(tmp_path))


def test_the_loop_s_dev_wheels_hold_conan_cpp_nanobind_and_python() -> None:
    from livery.workshop._composition import closure
    from livery.workshop._extensions import installed_declaration

    templates = {member.name: member.template for member in _e2e.LOOP_MEMBERS}
    assert templates["loop-echo"] == "python-library"
    assert templates["loop-cpp"] == "cpp-package"
    assert templates["loop-native"] == "nanobind-module"

    stack = _e2e.loop_stack()
    closed = closure(stack, installed_declaration)
    assert "nanobind" in stack
    assert "cpp" not in stack
    assert {"conan", "cpp", "python", "nanobind"} <= set(closed)

    devs = _e2e.dev_members(ROOT, stack)
    for member_path in (
        "extensions/conan",
        "extensions/cpp",
        "extensions/nanobind",
        "extensions/python",
    ):
        assert member_path in devs
