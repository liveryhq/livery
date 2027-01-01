"""The native seeds pass the native extensions' steps from their first commit.

The seeds are the workshop's, and the style and the lint steps are
the extensions', so each property spans both.
"""

from __future__ import annotations

import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

import livery.tools as tools
from livery.workshop import Package, PhaseContext
from livery.workshop import _steps as registry
from livery.workshop._tools import try_deployed_tool

# The workshop's test helper: pytest's pythonpath carries every tests
# directory, which basedpyright's search path does not.
from workshop_composed import seed_into  # pyright: ignore[reportMissingImports]


@pytest.fixture
def registered() -> Iterator[None]:
    """The extensions' steps registered, as the mount registers them when listed."""
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    for name in ("clang-format", "clang-tidy"):
        found = declaration(name)
        assert found is not None
        register_declared(name, found.additions)
    try:
        yield
    finally:
        registry.restore(state)


def _supplied() -> bool:
    try:
        return (
            tools.clang_format.opts(nofail=True, recorded=False)("--version").code == 0
        )
    except (OSError, tools.ToolError):
        return False


def _tidy_supplied() -> bool:
    repo_root = Path(__file__).resolve().parents[1]
    if any(
        try_deployed_tool(repo_root, name) is None
        for name in ("clang_tidy", "cmake", "ninja")
    ):
        return False
    try:
        return all(
            runner.opts(nofail=True, recorded=False)("--version").code == 0
            for runner in (tools.clang_tidy, tools.cmake, tools.ninja)
        )
    except (OSError, tools.ToolError):
        return False


@pytest.mark.parametrize(
    ("template", "listed", "name"),
    [
        ("cpp-package", ("cmake", "conan"), "acme-native"),
        ("nanobind-module", ("nanobind",), "ci-e2e-loop-loop-native"),
        ("nanobind-module", ("nanobind",), "x-y"),
    ],
)
def test_a_member_born_from_the_native_seeds_is_in_style(
    tmp_path: Path,
    registered: None,
    template: str,
    listed: tuple[str, ...],
    name: str,
) -> None:
    from livery.workshop._composition import closure
    from livery.workshop._extensions import installed_declaration
    from livery.workshop._shipped_files import settle_package

    if not _supplied():
        pytest.skip("clang-format is not supplied on this host")
    destination = tmp_path / "packages" / "native"
    seed_into(
        destination,
        template,
        {
            "package_name": name,
            "package_description": "A native member.",
            "namespace_package": "acme",
            "project_name": "acme",
        },
    )
    settle_package(destination, closure(listed, installed_declaration))
    assert (destination / ".clang-format").is_file()
    package = Package(
        directory=destination,
        path="packages/native",
        name=name,
        depends=(),
        extensions=listed,
    )
    suffixes = {
        suffix
        for entry in registry.step_for("format.clang-format").category_reads
        for suffix in entry.suffixes
    }
    sources = tuple(
        path
        for suffix in sorted(suffixes)
        for path in sorted(destination.rglob(f"*{suffix}"))
    )
    assert sources  # the seeds carry C or C++ to judge
    # The gate's own run over the files a run names, as `fm check <paths>`
    # hands them: clang-format's words from the package's directory, so
    # its own .clang-format sets the style.
    named = tuple(path.relative_to(destination).as_posix() for path in sources)
    registry.step_for("format.clang-format").run(
        PhaseContext(
            root=tmp_path,
            packages=(package,),
            package=package,
            files=tuple(f"{package.path}/{path}" for path in named),
            catalogue={package.path: tuple((path, "source") for path in named)},
        )
    )


@pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("cmake", "ninja", "cc", "c++"))
    or sys.platform == "win32",
    reason="the build needs the host's C++ toolchain; Windows builds with MSVC",
)
def test_a_tidy_finding_in_a_seeded_member_turns_the_gate_red(
    tmp_path: Path, registered: None
) -> None:
    from livery.extensions.cmake import _build as cmake_build
    from livery.workshop import answer
    from livery.workshop._composition import closure
    from livery.workshop._extensions import installed_declaration
    from livery.workshop._queries import COMPILE_COMMANDS
    from livery.workshop._shipped_files import settle_package

    if not _tidy_supplied():
        pytest.skip("clang-tidy/cmake/ninja not supplied in toolroom on this leg")

    from livery.workshop.testing import materialise_test_env

    materialise_test_env(
        tmp_path, Path(__file__).resolve().parents[1], ("cmake", "ninja"), offline=True
    )

    destination = tmp_path / "packages" / "native"
    seed_into(
        destination,
        "cpp-package",
        {
            "package_name": "acme-native",
            "package_description": "A native member.",
            "namespace_package": "acme",
            "project_name": "acme",
        },
    )
    settle_package(destination, closure(("cmake", "conan"), installed_declaration))
    package = Package(
        directory=destination,
        path="packages/native",
        name="acme-native",
        depends=(),
        extensions=("cmake", "conan"),
    )
    source = destination / "src" / "native.cpp"
    source.write_text(
        source.read_text().replace(
            "} // namespace native",
            "int branch(int a) {\n"
            "    if (a > 0) {\n"
            "        return 1;\n"
            "    } else {\n"
            "        return 1;\n"
            "    }\n"
            "}\n"
            "\n"
            "} // namespace native",
        )
    )
    from livery.workshop._sdk_host import bind_workshop_host

    with bind_workshop_host(tmp_path):
        cmake_build.gate_build(package, tmp_path)
    database = answer(package, COMPILE_COMMANDS)
    assert database is not None and database.is_file()
    rel_src = source.relative_to(destination).as_posix()
    with pytest.raises(BaseException, match="clang-tidy") as caught:
        registry.step_for("lint.clang-tidy").run(
            PhaseContext(
                root=tmp_path,
                packages=(package,),
                package=package,
                files=(f"{package.path}/{rel_src}",),
                catalogue={package.path: ((rel_src, "source"),)},
            )
        )
    assert "branch" in str(caught.value) or "bugprone" in str(caught.value)
