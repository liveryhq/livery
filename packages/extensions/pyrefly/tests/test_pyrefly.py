"""The pyrefly extension: unlisted it does nothing; listed, it checks every platform."""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

import livery.tools as tools
from livery.workshop import Package, PhaseContext
from livery.workshop import _steps as registry

CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
)


@pytest.fixture
def registered() -> Iterator[None]:
    """Pyrefly's step registered, as the mount registers a listed extension's."""
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    found = declaration("pyrefly")
    assert found is not None
    register_declared("pyrefly", found.additions)
    try:
        yield
    finally:
        registry.restore(state)


def _workspace(root: Path, extensions: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(CONTRACT + f"extensions = {extensions}\n")
    return root


# The refusal first: installed and not listed, the extension does nothing.


def test_unlisted_it_registers_no_step_requires_no_tool_and_writes_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _registry as footman_registry
    from livery.workshop._extensions import mount_extensions
    from livery.workshop._shipped_files import deliver
    from livery.workshop._steps import steps_by_name, tools_for

    root = _workspace(tmp_path / "ws", "[]")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    state = registry.snapshot()
    try:
        with footman_registry.capture():
            assert mount_extensions(root) == ()
        assert "typecheck.pyrefly" not in steps_by_name()
        assert "pyrefly" not in {tool for tool, _ in tools_for(("python",))}
        deliver(root)
        assert not (root / "pyrefly.toml").exists()
        # Listed, the mount registers the step under the listed name,
        # the tool joins the profile, and the sync writes the file.
        (root / "workshop.toml").write_text(CONTRACT + 'extensions = ["pyrefly"]\n')
        with footman_registry.capture():
            assert mount_extensions(root) == ("pyrefly",)
        assert steps_by_name()["typecheck.pyrefly"].extension == "pyrefly"
        assert "pyrefly" in {tool for tool, _ in tools_for(("python",))}
        deliver(root)
        written = tomllib.loads((root / "pyrefly.toml").read_text())
        assert written["errors"]["deprecated"] == "error"
    finally:
        registry.restore(state)


# The step: the configured whole, or the narrowed paths in scope.


def _member(root: Path, name: str) -> Package:
    directory = root / "packages" / name
    (directory / "src").mkdir(parents=True)
    (directory / "tests").mkdir()
    (directory / "src" / f"{name}.py").write_text("")
    (directory / "tests" / f"test_{name}.py").write_text("")
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"acme-{name}",
        depends=(),
        extensions=("python",),
    )


def test_the_whole_is_a_call_with_no_path_and_a_narrowed_run_names_its_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(tools, "pyrefly", lambda *argv: calls.append(argv))
    one = _member(tmp_path, "one")
    two = _member(tmp_path, "two")
    record = registry.step_for("typecheck.pyrefly")
    # Every member reached: pyrefly reads pyrefly.toml with no path argument.
    record.run(PhaseContext(root=tmp_path, packages=(one, two)))
    assert calls == [("check",)]
    # Narrowed to one member: default check-tests = true checks src and tests.
    calls.clear()
    record.run(PhaseContext(root=tmp_path, packages=(one, two), subset=(one,)))
    assert calls == [("check", "packages/one/src", "packages/one/tests")]
    # The words after -- on the step's own verb reach pyrefly's check before paths.
    calls.clear()
    words = ("--summarize-errors",)
    record.run(PhaseContext(root=tmp_path, packages=(one, two), arguments=words))
    record.run(
        PhaseContext(root=tmp_path, packages=(one, two), subset=(one,), arguments=words)
    )
    assert calls == [
        ("check", *words),
        ("check", *words, "packages/one/src", "packages/one/tests"),
    ]
    # With check-tests = false at root, narrowed runs pass only src and
    # test-only edits skip the step cleanly (never passing excluded tests/).
    _workspace(tmp_path, '["pyrefly"]')
    (tmp_path / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["pyrefly"]\n\n'
        + "[phases.typecheck.pyrefly]\ncheck-tests = false\n"
    )
    calls.clear()
    record.run(PhaseContext(root=tmp_path, packages=(one, two), subset=(one,)))
    assert calls == [("check", "packages/one/src")]
    calls.clear()
    record.run(
        PhaseContext(
            root=tmp_path,
            packages=(one, two),
            subset=(one,),
            tests={"packages/one": ("packages/one/tests/test_one.py",)},
        )
    )
    assert calls == []


# The file: the workshop writes it, and a bare pyrefly reads what the gate reads.


def test_a_workspace_without_python_members_checks_its_tasks_file(
    tmp_path: Path,
) -> None:
    from livery.workshop._shipped_files import deliver

    bare = _workspace(tmp_path / "bare", '["pyrefly"]')
    deliver(bare)
    written = tomllib.loads((bare / "pyrefly.toml").read_text())
    assert written["project-includes"] == ["tasks.py"]


def test_search_path_follows_toolroom_stubs_config(tmp_path: Path) -> None:
    from livery.workshop._shipped_files import deliver

    root = _workspace(tmp_path / "ws", '["pyrefly"]')
    deliver(root)
    assert tomllib.loads((root / "pyrefly.toml").read_text())["search-path"] == [
        "typings"
    ]

    (root / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["pyrefly"]\n\n[toolroom.stubs]\npython = "custom/stubs"\n'
    )
    deliver(root)
    assert tomllib.loads((root / "pyrefly.toml").read_text())["search-path"] == [
        "custom/stubs"
    ]

    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["pyrefly"]\n\n[toolroom.stubs]\npython = ""\n'
    )
    deliver(root)
    text = (root / "pyrefly.toml").read_text()
    assert "search-path" not in tomllib.loads(text)
    assert "toolroom.restub" not in text
