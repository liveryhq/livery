"""The typos extension: unlisted it does nothing; listed, it spell-checks."""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

import livery.toolroom.tools as tools
from livery.footman import Failed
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
    """Typos's step registered, as the mount registers a listed extension's."""
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    found = declaration("typos")
    assert found is not None
    register_declared("typos", found.additions)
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
        assert "lint.typos" not in steps_by_name()
        assert "typos" not in {tool for tool, _ in tools_for(())}
        deliver(root)
        assert not (root / "typos.toml").exists()
        # Listed, the mount registers the step under the listed name,
        # the tool joins the profile, and the sync writes the file and
        # recommends the editor extension.
        (root / "workshop.toml").write_text(CONTRACT + 'extensions = ["typos"]\n')
        with footman_registry.capture():
            assert mount_extensions(root) == ("typos",)
        assert steps_by_name()["lint.typos"].extension == "typos"
        assert "typos" in {tool for tool, _ in tools_for(())}
        deliver(root)
        written = tomllib.loads((root / "typos.toml").read_text())
        assert "notes" in written["files"]["extend-exclude"]
        assert "uv.lock" in written["files"]["extend-exclude"]
        assert (
            '"tekumara.typos-vscode"'
            in (root / ".vscode" / "extensions.json").read_text()
        )
    finally:
        registry.restore(state)


# The step: typos's words, which the workshop runs over the paths a run reaches.


class _Typos:
    """typos's toolroom handle, standing in: each call's words recorded."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *argv: str) -> None:
        self.calls.append(argv)


def _run(
    root: Path,
    paths: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
    *,
    fix: bool = False,
    safe: bool = False,
    arguments: tuple[str, ...] = (),
) -> None:
    """Run lint.typos over *paths* through the workshop, judging or fixing."""
    monkeypatch.setattr(registry, "scoped_paths", lambda ctx, step: paths)
    record = registry.step_for("lint.typos")
    body = record.fix if fix else record.run
    assert body is not None
    body(PhaseContext(root=root, packages=(), safe=safe, arguments=arguments))


def test_step_hands_typos_its_words_in_each_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    typos = _Typos()
    monkeypatch.setattr(tools, "typos", typos)
    member = Package(
        directory=tmp_path / "packages" / "one",
        path="packages/one",
        name="acme-one",
        depends=(),
        extensions=("python",),
    )
    (member.directory / "src").mkdir(parents=True)
    ctx = PhaseContext(root=tmp_path, packages=(member,))
    record = registry.step_for("lint.typos")
    record.run(ctx)
    assert record.fix is not None
    record.fix(ctx)
    record.fix(PhaseContext(root=tmp_path, packages=(member,), safe=True))
    assert typos.calls == [
        ("--force-exclude",),
        ("--force-exclude", "--write-changes"),
        ("--force-exclude", "--write-changes"),
    ]
    # The words after -- on lint.typos reach its call in each mode.
    typos.calls.clear()
    ctx = PhaseContext(
        root=tmp_path, packages=(member,), arguments=("--format", "brief")
    )
    record.run(ctx)
    record.fix(ctx)
    assert typos.calls == [
        ("--force-exclude", "--format", "brief"),
        ("--force-exclude", "--write-changes", "--format", "brief"),
    ]


def test_live_typos_checks_excludes_and_fixes_with_delivered_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    from livery.workshop._shipped_files import deliver

    root = _workspace(tmp_path / "ws", '["typos"]')
    deliver(root)
    monkeypatch.chdir(root)
    target = root / "README.md"
    target.write_text("# Overview\n\nThis is teh document.\n")
    with pytest.raises(Failed, match="exited"):
        _run(root, (str(target),), monkeypatch)
    # --fix rewrites unambiguous typos in place, after which check passes.
    _run(root, (str(target),), monkeypatch, fix=True)
    assert target.read_text() == "# Overview\n\nThis is the document.\n"
    _run(root, (str(target),), monkeypatch)
    # Excluded paths follow typos.toml even when passed explicitly (--force-exclude).
    (root / "notes").mkdir()
    draft = root / "notes" / "draft.md"
    draft.write_text("teh excluded typo\n")
    _run(root, (str(draft),), monkeypatch)
    assert draft.read_text() == "teh excluded typo\n"
