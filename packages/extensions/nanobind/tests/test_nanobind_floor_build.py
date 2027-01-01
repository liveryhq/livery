"""The floor leg on a real library whose declared floor is too low."""

from __future__ import annotations

from pathlib import Path

import pytest

from extensions_nanobind_builds import (
    build_on_the_host,
    build_rig_fixture,  # noqa: F401
    consume_the_library,
    render_chain,
    render_library,
)
from extensions_nanobind_host import _bind_nanobind_sdk_host as _bind_nanobind_sdk_host
from extensions_nanobind_steps import python_steps_fixture  # noqa: F401
from livery.extensions.nanobind import _ci
from livery.workshop._packages import Package


# Two conan creates and a wheel build, on the host: the leg treats the floor the
# same whatever builds the wheel.
def test_a_floor_whose_header_lacks_the_symbol_fails_the_leg(
    build_rig: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole route, end to end, on the version that must fail.

    The library is released twice: 0.1.0, whose header has no
    ``area``, and 0.2.0, which adds it. The extension calls ``area``
    and floors the library at 0.1.0, which is a lie. The leg
    restores 0.1.0 from its release, pins conan to it, and the
    compile says what is missing.
    """
    from livery.extensions.conan import _package as _conan
    from livery.forge.testing import FakeForge
    from livery.workshop._packages import Edge

    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "conan-home"))
    library = render_library(tmp_path)
    _conan.stamp_version(library).stamp("0.1.0")
    _conan.build(library, tmp_path)
    saved = _conan.save_cache(library, "0.1.0", library.directory / "dist")
    # 0.2.0 adds the symbol the extension calls.
    header = library.directory / "src" / "geometry.hpp"
    header.write_text(
        header.read_text().replace(
            "const char* version();",
            "const char* version();\n\ndouble area(double width, double height);",
        )
    )
    source = library.directory / "src" / "geometry.cpp"
    source.write_text(
        source.read_text().replace(
            'const char* version() { return "0.1.0"; }',
            'const char* version() { return "0.1.0"; }\n\n'
            "double area(double width, double height) { return width * height; }",
        )
    )
    _conan.stamp_version(library).stamp("0.2.0")
    _conan.build(library, tmp_path)
    # The floor's package leaves this machine's cache, so the leg has
    # to fetch it back from the release to build at all.
    _conan._conan(library.directory, "remove", "acme-geometry/0.1.0", "-c")

    extension = render_chain(tmp_path)
    consume_the_library(extension)
    build_on_the_host(extension)
    native = extension.directory / "src" / "acme" / "ext" / "_native.cpp"
    native.write_text(
        native.read_text().replace(
            "NB_MODULE(_native, m) {",
            "NB_MODULE(_native, m) {\n"
            '    m.def("area", []() { return geometry::area(2.0, 3.0); });',
        )
    )
    package = Package(
        directory=extension.directory,
        path="packages/ext",
        name="acme-ext",
        depends=(Edge(path="packages/geometry", kind="build", floor="0.1.0"),),
        extensions=("nanobind",),
    )

    from livery.forge import RegistryKind, Unsupported
    from livery.workshop import upload_release_assets

    class _NoConanRegistry(FakeForge):
        def registry_url(self, kind: RegistryKind, owner: str) -> str:
            if kind == "conan":
                raise Unsupported("this forge hosts no conan registry")
            return super().registry_url(kind, owner)

    fake: FakeForge = _NoConanRegistry()
    fake.create_repo("acme", "ws")
    repository = fake.repository("acme", "ws")
    tag = "packages/geometry/v0.1.0"
    fake.create_tag("acme", "ws", tag)
    upload_release_assets(
        tmp_path,
        package=library,
        version="0.1.0",
        files=[saved],
        repository=repository,
    )
    monkeypatch.setattr("livery.workshop.this_repository", lambda _root: repository)
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: repository
    )
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _root: fake)

    with pytest.raises(BaseException) as caught:
        _ci.floor_legs(package, tmp_path, {"packages/geometry": "0.2.0"})
    message = str(caught.value)
    assert "area" in message, message
