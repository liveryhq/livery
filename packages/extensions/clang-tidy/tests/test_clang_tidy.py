"""The clang-tidy extension: unlisted, nothing; listed, it lints each cpp package."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from livery.tools import Result
from livery.tools.testing import answers as tool_answers
from livery.workshop import Package, PhaseContext
from livery.workshop import _queries as queries_mod
from livery.workshop import _steps as registry
from livery.workshop._queries import Query

CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
)


@pytest.fixture
def registered() -> Iterator[None]:
    """clang-tidy's step registered, as the mount registers a listed extension's."""
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    found = declaration("clang-tidy")
    assert found is not None
    register_declared("clang-tidy", found.additions)
    try:
        yield
    finally:
        registry.restore(state)


def _native(root: Path) -> Package:
    """A member listing cmake and conan in a git checkout, one source in it."""
    directory = root / "packages" / "native"
    (directory / "src").mkdir(parents=True)
    (directory / "workshop.toml").write_text('name = "acme-native"\n')
    (directory / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\n")
    (directory / "src" / "native.cpp").write_text("int main() { return 0; }\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return Package(
        directory=directory,
        path="packages/native",
        name="acme-native",
        depends=(),
        extensions=("cmake", "conan"),
    )


def test_unlisted_it_registers_no_step_requires_no_tool_and_writes_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _registry as footman_registry
    from livery.workshop._extensions import mount_extensions
    from livery.workshop._shipped_files import deliver
    from livery.workshop._steps import steps_by_name, tools_for

    root = tmp_path / "ws"
    _native(root)
    (root / "workshop.toml").write_text(CONTRACT + 'extensions = ["cmake", "conan"]\n')
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    state = registry.snapshot()
    try:
        with footman_registry.capture():
            assert mount_extensions(root) == ("cmake", "cpp", "conan")
        assert "lint.clang-tidy" not in steps_by_name()
        assert "clang_tidy" not in {t for t, _ in tools_for(("cpp",))}
        deliver(root)
        assert not (root / "packages" / "native" / ".clang-tidy").exists()
        (root / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["clang-tidy", "cmake", "conan"]\n'
        )
        with footman_registry.capture():
            assert mount_extensions(root) == ("clang-tidy", "cmake", "cpp", "conan")
        record = steps_by_name()["lint.clang-tidy"]
        assert record.extension == "clang-tidy"
        assert record.after == ("build.configure",)
        assert "clang_tidy" in {t for t, _ in tools_for(("cpp",))}
        deliver(root)
        checks = (root / "packages" / "native" / ".clang-tidy").read_text()
        assert "each C or C++ package" in checks
        assert 'WarningsAsErrors: "*"' in checks
    finally:
        registry.restore(state)


def test_step_waits_for_database_and_passes_extra_args_and_refuses_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    package = _native(tmp_path)
    record = registry.step_for("lint.clang-tidy")
    ctx = PhaseContext(
        root=tmp_path,
        packages=(package,),
        package=package,
        files=("packages/native/src/native.cpp",),
        catalogue={"packages/native": (("src/native.cpp", "source"),)},
    )
    # Not configured yet: no database, nothing to lint against.
    with tool_answers() as calls:
        record.run(ctx)
    assert calls == []

    database = package.directory / "build" / "gate" / "compile_commands.json"
    database.parent.mkdir(parents=True)
    database.write_text("[]")

    orig_answer = queries_mod.answer

    def fake_answer(
        subject: object, query: Query[object], *, lookup: object = None
    ) -> object:
        if query.name == "cpp.clang-extra-args":
            return ("--extra-arg=-resource-dir=/res",)
        return orig_answer(subject, query)  # type: ignore[arg-type]

    monkeypatch.setattr(queries_mod, "answer", fake_answer)
    # A run installs only the tools its change needs, so clang-tidy may be absent.
    # Report it as found on every machine: the answers below then stand in for it.
    monkeypatch.setattr(shutil, "which", lambda name, **_kwargs: name)
    source = package.directory / "src" / "native.cpp"

    with tool_answers({("clang-tidy",): Result(0)}) as calls:
        record.run(ctx)
    assert len(calls) == 1
    assert list(calls[0].argv[1:]) == [
        "-p",
        str(database.parent),
        "--extra-arg=-resource-dir=/res",
        str(source),
    ]

    # Words after -- go before the files.
    with tool_answers({("clang-tidy",): Result(0)}) as calls:
        record.run(
            PhaseContext(
                root=tmp_path,
                packages=(package,),
                package=package,
                files=("packages/native/src/native.cpp",),
                catalogue={"packages/native": (("src/native.cpp", "source"),)},
                arguments=("--checks=-*,bugprone-*",),
            )
        )
    assert list(calls[0].argv[1:]) == [
        "-p",
        str(database.parent),
        "--extra-arg=-resource-dir=/res",
        "--checks=-*,bugprone-*",
        str(source),
    ]

    # A finding refuses cleanly.
    failing = Result(1, stdout="native.cpp:1:1: error: bugprone-branch-clone\n")
    with (
        tool_answers({("clang-tidy",): failing}),
        pytest.raises(BaseException, match="clang-tidy"),
    ):
        record.run(ctx)
