"""Packages rendered from the seeds, and the host that builds them."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from extensions_nanobind_workspace import seed_into
from livery.extensions.nanobind import _container
from livery.workshop._packages import Package

REPO_ROOT = Path(__file__).resolve().parents[4]


def toolchain_gap() -> str:
    """Why a native build cannot run here; empty when it can."""
    missing = [t for t in ("cc", "c++") if shutil.which(t) is None]
    if missing:
        return f"host toolchain incomplete: {', '.join(missing)} missing"
    if not (REPO_ROOT / "toolroom.lock").is_file():
        return "toolroom.lock missing at repo root"
    if sys.platform == "win32":
        return "MSVC arming on this runner is unverified"
    return ""


@pytest.fixture(name="build_rig")
def build_rig_fixture(tmp_path: Path) -> None:
    """Skip unless this host can build a native package in *tmp_path*.

    A fixture rather than a marker, because the second half of the
    question is about the workspace the test builds in: a temporary
    directory holds no receipts, so conan and the provider have to come
    from the entered environment there. A marker is decided once at
    import, before any workspace exists, and asked the host about the
    compiler alone.
    """
    if gap := toolchain_gap():
        pytest.skip(gap)
    from livery.workshop.testing import materialise_test_env

    try:
        materialise_test_env(
            tmp_path,
            REPO_ROOT,
            ("cmake", "ninja", "conan", "cmake_conan", "abi3audit"),
            offline=True,
        )
    except Exception as error:
        pytest.skip(f"toolroom env unavailable offline: {error}")
    if gap := _container.conan_tools(tmp_path)[2]:
        pytest.skip(gap)
    import sysconfig

    is_ft = sysconfig.get_config_var("Py_GIL_DISABLED") == 1
    current_py = (
        f"{sys.version_info.major}.{sys.version_info.minor}{'t' if is_ft else ''}"
    )
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["nanobind", "conan", "cmake"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        f'[ci]\npython-versions = ["{current_py}"]\n',
        encoding="utf-8",
    )


def package_at(
    directory: Path,
    name: str,
    *,
    extensions: tuple[str, ...] = ("nanobind",),
) -> Package:
    """A package listing nanobind, or the *extensions* given."""
    return Package(
        directory=directory,
        path=f"packages/{directory.name}",
        name=name,
        depends=(),
        extensions=extensions,
    )


def render_chain(tmp_path: Path) -> Package:
    """A nanobind package's seeds, python's then the leaf's."""
    destination = tmp_path / "packages" / "ext"
    seed_into(
        destination,
        "nanobind-module",
        {
            "package_name": "acme-ext",
            "package_description": "acme-ext: a compiled extension.",
            "namespace_package": "acme",
            "author_name": "Acme Author",
            "author_email": "author@acme.example",
            "copyright_year": "2026",
            "project_name": "acme",
        },
    )
    return package_at(destination, "acme-ext")


def render_library(tmp_path: Path) -> Package:
    """A rendered cpp-conan library beside the extension, named acme-geometry."""
    destination = tmp_path / "packages" / "geometry"
    seed_into(
        destination,
        "cpp-package",
        {
            "package_name": "acme-geometry",
            "package_description": "acme-geometry: a native library.",
            "namespace_package": "acme",
            "author_name": "Acme Author",
            "author_email": "author@acme.example",
            "copyright_year": "2026",
            "project_name": "acme",
        },
    )
    return package_at(destination, "acme-geometry", extensions=("cmake", "conan"))


def consume_the_library(package: Package) -> None:
    """Make the rendered extension call the sibling Conan library at HEAD.

    Replaces the template's Conan Center ``fmt`` requirement with the
    first-party sibling so the wheel builds prove Conan + CMake +
    ``conanws.yml`` without paying a cold third-party download and
    compile, inside the Docker container or on the host
    (``test_the_rendered_extension_configures_from_its_preset`` still
    proves unmodified ``fmt/[>=11.0]`` resolution on the host).
    """
    recipe = package.directory / "conanfile.py"
    recipe.write_text(
        recipe.read_text().replace(
            'requires = ("fmt/[>=11.0]",)',
            'requires = ("acme-geometry/[^0.1.0]",)',
        )
    )
    cmake = package.directory / "CMakeLists.txt"
    cmake.write_text(
        cmake.read_text()
        .replace(
            "find_package(fmt REQUIRED)",
            "find_package(acme-geometry REQUIRED)",
        )
        .replace(
            "target_link_libraries(_native PRIVATE fmt::fmt)",
            "target_link_libraries(_native PRIVATE acme-geometry::acme-geometry)",
        )
    )
    native = package.directory / "src" / "acme" / "ext" / "_native.cpp"
    native.write_text(
        native.read_text()
        .replace(
            "#include <fmt/format.h>",
            "#include <geometry.hpp>",
        )
        .replace(
            'fmt::format("native hello from {}", kPackage)',
            'std::string("native hello from ") + kPackage',
        )
        .replace(
            "NB_MODULE(_native, m) {",
            "NB_MODULE(_native, m) {\n"
            '    m.def("library_version",'
            " []() { return std::string(geometry::version()); });",
        )
    )
    stub = package.directory / "src" / "acme" / "ext" / "_native.pyi"
    stub.write_text(
        stub.read_text()
        + "\ndef library_version() -> str:\n"
        + '    """Return the linked sibling library version."""\n'
    )
    tests = package.directory / "tests" / "test_ext_package.py"
    tests.write_text(
        tests.read_text()
        + "\n\ndef test_the_library_beside_it_is_linked_at_head() -> None:\n"
        "    from acme.ext._native import library_version\n\n"
        '    assert library_version() == "0.1.0"\n'
    )


def extension_beside_its_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Package:
    """The rendered extension, calling the rendered library through conanws.yml."""
    from livery.extensions.conan import _package as _conan

    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "conan-home"))
    render_library(tmp_path)
    package = render_chain(tmp_path)
    consume_the_library(package)
    (tmp_path / _conan.WORKSPACE_FILE).write_text(_conan.workspace_file(tmp_path))
    return package


def build_on_the_host(package: Package) -> None:
    """Have *package* build its wheels with uv, not with cibuildwheel."""
    contract = package.directory / "workshop.toml"
    text = contract.read_text("utf-8")
    assert text.count("[nanobind]\n") == 1
    contract.write_text(
        text.replace("[nanobind]\n", '[nanobind]\nwheel-builder = "host"\n'),
        encoding="utf-8",
    )
