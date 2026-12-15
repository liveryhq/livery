"""The rumdl extension: unlisted it does nothing; listed, it checks Markdown."""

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
    """Rumdl's steps registered, as the mount registers a listed extension's."""
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    found = declaration("rumdl")
    assert found is not None
    register_declared("rumdl", found.additions)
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
        assert "format.rumdl" not in steps_by_name()
        assert "lint.rumdl" not in steps_by_name()
        assert "rumdl@!windows-arm" not in {tool for tool, _ in tools_for(())}
        deliver(root)
        assert not (root / ".rumdl.toml").exists()
        # Listed, the mount registers both steps under the listed name,
        # the tool joins the profile, and the sync writes the file and
        # recommends the editor extension.
        (root / "workshop.toml").write_text(CONTRACT + 'extensions = ["rumdl"]\n')
        with footman_registry.capture():
            assert mount_extensions(root) == ("rumdl",)
        steps = steps_by_name()
        assert {steps[name].extension for name in ("format.rumdl", "lint.rumdl")} == {
            "rumdl"
        }
        assert "rumdl@!windows-arm" in {tool for tool, _ in tools_for(())}
        deliver(root)
        written = tomllib.loads((root / ".rumdl.toml").read_text())
        assert written["global"]["cache-dir"] == ".workshop/.cache/rumdl"
        assert "notes" in written["global"]["exclude"]
        assert "CHANGELOG.md" in written["global"]["exclude"]
        assert "**/CHANGELOG.md" in written["global"]["exclude"]
        assert "rvben.rumdl" in (root / ".vscode" / "settings.json").read_text()
        assert '"rvben.rumdl"' in (root / ".vscode" / "extensions.json").read_text()
    finally:
        registry.restore(state)


# The steps: rumdl's words, which the workshop runs over the paths a run reaches.


class _Rumdl:
    """rumdl's toolroom handle, standing in: each call's words recorded."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *argv: str) -> None:
        self.calls.append(argv)


def _run(
    name: str,
    root: Path,
    paths: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
    *,
    fix: bool = False,
    safe: bool = False,
    arguments: tuple[str, ...] = (),
) -> None:
    """Run the step *name* over *paths* through the workshop, judging or fixing."""
    monkeypatch.setattr(registry, "scoped_paths", lambda ctx, step: paths)
    record = registry.step_for(name)
    body = record.fix if fix else record.run
    assert body is not None
    body(PhaseContext(root=root, packages=(), safe=safe, arguments=arguments))


def test_each_step_hands_rumdl_its_words_in_each_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    rumdl = _Rumdl()
    monkeypatch.setattr(tools, "rumdl", rumdl)
    member = Package(
        directory=tmp_path / "packages" / "one",
        path="packages/one",
        name="acme-one",
        depends=(),
        extensions=("python",),
    )
    (member.directory / "docs").mkdir(parents=True)
    ctx = PhaseContext(root=tmp_path, packages=(member,))
    for name in ("format.rumdl", "lint.rumdl"):
        record = registry.step_for(name)
        record.run(ctx)
        assert record.fix is not None
        record.fix(ctx)
        record.fix(PhaseContext(root=tmp_path, packages=(member,), safe=True))
    cache = "--cache-dir=.workshop/.cache/rumdl"
    assert rumdl.calls == [
        ("fmt", "--check", cache),
        ("fmt", cache),
        ("fmt", cache),
        ("check", cache),
        ("check", "--fix", cache),
        ("check", "--fix", cache),
    ]
    # The words after -- on a step's own verb reach its call, in each mode.
    rumdl.calls.clear()
    ctx = PhaseContext(root=tmp_path, packages=(member,), arguments=("--quiet",))
    for name in ("format.rumdl", "lint.rumdl"):
        record = registry.step_for(name)
        record.run(ctx)
        assert record.fix is not None
        record.fix(ctx)
    assert [call[-1] for call in rumdl.calls] == ["--quiet"] * 4


def test_live_rumdl_checks_and_fixes_markdown_with_delivered_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    from livery.workshop._shipped_files import deliver

    root = _workspace(tmp_path / "ws", '["rumdl"]')
    deliver(root)
    monkeypatch.chdir(root)
    doc = root / "README.md"
    doc.write_text("# Title\n\n\n\nBody text.\n")
    with pytest.raises(Failed, match="exited"):
        _run("lint.rumdl", root, (str(doc),), monkeypatch)
    # Disabling MD012 via -- passes the words through to rumdl.
    _run(
        "lint.rumdl",
        root,
        (str(doc),),
        monkeypatch,
        arguments=("--disable", "MD012"),
    )
    # --fix rewrites the multiple blank lines, after which check and fmt pass.
    _run("lint.rumdl", root, (str(doc),), monkeypatch, fix=True)
    assert doc.read_text() == "# Title\n\nBody text.\n"
    _run("lint.rumdl", root, (str(doc),), monkeypatch)
    _run("format.rumdl", root, (str(doc),), monkeypatch)


def test_a_foreign_file_a_run_names_reaches_no_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    rumdl = _Rumdl()
    monkeypatch.setattr(tools, "rumdl", rumdl)
    (tmp_path / "mod.py").write_text("x = 1\n")
    (tmp_path / "README.md").write_text("# Title\n")
    ctx = PhaseContext(
        root=tmp_path,
        packages=(),
        files=("mod.py", "README.md"),
        catalogue={".": (("mod.py", "source"), ("README.md", "readme"))},
    )
    registry.step_for("lint.rumdl").run(ctx)
    assert rumdl.calls == [
        ("check", "--cache-dir=.workshop/.cache/rumdl", str(tmp_path / "README.md"))
    ]
