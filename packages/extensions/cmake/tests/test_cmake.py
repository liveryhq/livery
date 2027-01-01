"""The cmake extension as a distribution of its own: what it composes, and the kit."""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

from livery.workshop._steps import StepRecord, restore, snapshot, steps_by_name
from livery.workshop.testing import CLAUSES, Clause, Subject

CONTRACT = """\
[workspace]
name = "acme"
description = "The acme monorepo (virtual root)."
namespace = "acme"
authors = [{ name = "Acme", email = "dev@acme.test" }]
copyright-year = "2026"
extensions = []
"""


@pytest.fixture
def registered() -> Iterator[tuple[StepRecord, ...]]:
    """Cmake's steps registered, as the mount registers a listed extension's.

    The records registered under cmake's name; the registry is put back
    after the test.
    """
    from livery.workshop._extensions import declaration, register_declared

    state = snapshot()
    found = declaration("cmake")
    assert found is not None
    register_declared("cmake", found.additions)
    try:
        yield tuple(
            record for record in steps_by_name().values() if record.extension == "cmake"
        )
    finally:
        restore(state)


def test_its_own_distribution_ships_cmake() -> None:
    from importlib.metadata import distribution

    from livery.workshop._extensions import declaration, shipping_distribution

    found = {
        entry.name: entry.value
        for entry in distribution("livery-extensions-cmake").entry_points
        if entry.group == "workshop.extensions"
    }
    assert found == {"cmake": "livery.extensions.cmake"}
    shipped = shipping_distribution("livery.extensions.cmake")
    assert shipped is not None and shipped.name == "livery-extensions-cmake"
    declared = declaration("cmake")
    assert declared is not None
    # cmake names no language: a package lists it alone and builds with
    # the compilers the host provides.
    assert declared.requires == ()


def test_a_member_listing_cmake_composes_livery_extensions_cmake_into_the_dev_group(
    tmp_path: Path,
) -> None:
    from livery.workshop._shipped_files import outputs

    root = tmp_path / "acme"
    member = root / "packages" / "lib"
    member.mkdir(parents=True)
    (root / "workshop.toml").write_text(CONTRACT)

    def dev_group() -> list[str]:
        (composed,) = [o for o in outputs(root) if o.path == "pyproject.toml"]
        groups = tomllib.loads(composed.body.decode())["dependency-groups"]
        return list(groups["dev"])

    # With conan alone at the root, nothing of cmake's distribution reaches
    # the dev group.
    (member / "workshop.toml").write_text('name = "acme-lib"\n')
    (root / "workshop.toml").write_text(
        CONTRACT.replace("extensions = []", 'extensions = ["conan"]')
    )
    assert "livery-extensions-cmake" not in dev_group()
    # Listed, cmake's distribution joins the dev group, so a sync
    # installs what the member's steps run.
    (root / "workshop.toml").write_text(
        CONTRACT.replace("extensions = []", 'extensions = ["cmake", "conan"]')
    )
    assert "livery-extensions-cmake" in dev_group()


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_cmake_conforms(clause: Clause, registered: tuple[StepRecord, ...]) -> None:
    assert {record.name for record in registered} == {
        "build.configure",
        "build.compile",
        "test.ctest",
    }
    subject = Subject(
        "livery.extensions.cmake",
        sets=(("cmake",), ("cmake", "conan")),
        steps=registered,
    )
    assert clause.judge(subject) == []


def test_cmake_conan_configure_and_runtime_bin_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``cmake`` wires Conan toolchain/deps, refuses dual staticlibs, adds PATH."""
    from livery.workshop import _extensions

    if not _extensions.ships_declaration("rust"):
        pytest.skip("not installed here: rust")

    import livery.extensions.conan as conan
    from livery.extensions.cmake import _build
    from livery.footman import Failed
    from livery.workshop._packages import Package
    from livery.workshop._sdk_host import bind_workshop_host
    from livery.workshop_sdk import ExecResult

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["cmake", "conan", "rust"]\n',
        encoding="utf-8",
    )
    for folder, name in (("ffi-a", "acme-ffi-a"), ("ffi-b", "acme-ffi-b")):
        d = root / "packages" / folder
        d.mkdir(parents=True)
        (d / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\npublish = false\n',
            encoding="utf-8",
        )
        (d / "conanfile.py").write_text(
            f'name = "{name}"\nversion = "0.1.0"\n'
            'options = {"shared": [True, False]}\n'
            'default_options = {"shared": False}\n',
            encoding="utf-8",
        )
    app_dir = root / "packages" / "app"
    app_dir.mkdir(parents=True)
    (app_dir / "conanfile.py").write_text(
        'requires = ("acme-ffi-a/[^0.1.0]", "acme-ffi-b/[^0.1.0]")\n',
        encoding="utf-8",
    )
    app = Package(
        app_dir, "packages/app", "acme-app", (), extensions=("cmake", "conan")
    )

    cmake_calls: list[tuple[str, ...]] = []
    ctest_envs: list[dict[str, str]] = []

    def _fake_exec(
        argv: object,
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        **_kw: object,
    ) -> ExecResult:
        del cwd
        args = tuple(str(x) for x in argv)  # type: ignore[attr-defined]
        stem = Path(args[0]).stem
        if stem == "cmake":
            cmake_calls.append(args[1:])
        elif stem == "ctest":
            ctest_envs.append(dict(env or {}))
        return ExecResult(0)

    monkeypatch.setattr(_build, "_exec", _fake_exec)
    monkeypatch.setattr(_build, "toolchain_env", lambda: {"PATH": ""})

    with bind_workshop_host(root, extension="cmake"):
        # 1. Dual staticlibs refuse before install_consumer or cmake runs.
        with pytest.raises(Failed, match="acme-ffi-a"):
            _build.configure(app)
        assert cmake_calls == []

        # 2. Single Rust package: installs Conan deps and passes toolchain + build_type.
        (app_dir / "conanfile.py").write_text(
            'requires = ("acme-ffi-a/[^0.1.0]",)\n', encoding="utf-8"
        )
        bin_dir = tmp_path / "ffi-a-bin"
        bin_dir.mkdir()

        def fake_install(
            pkg_dir: Path,
            ws_root: Path,
            *,
            generators: tuple[str, ...],
            output_dir: Path,
            env: dict[str, str],
        ) -> dict[str, str]:
            del pkg_dir, ws_root, generators, env
            gen_dir = output_dir / "build" / "Release" / "generators"
            gen_dir.mkdir(parents=True, exist_ok=True)
            (gen_dir / "conan_toolchain.cmake").write_text("# tc\n", encoding="utf-8")
            (gen_dir / "acme-ffi-a-release-data.cmake").write_text(
                f'set(acme-ffi-a_BIN_DIRS_RELEASE "{(tmp_path / "missing").as_posix()}"'
                f' "{bin_dir.as_posix()}" "{bin_dir.as_posix()}")\n',
                encoding="utf-8",
            )
            return {"build_type": "Release"}

        monkeypatch.setattr(conan, "install_consumer", fake_install)
        _build.configure(app)
        assert any(arg.startswith("-DCMAKE_TOOLCHAIN_FILE=") for arg in cmake_calls[-1])
        assert "-DCMAKE_BUILD_TYPE=Release" in cmake_calls[-1]

        # When caller passes toolchain and build_type, or toolchain absent, no dupes.
        _build.configure(
            app, ("-DCMAKE_TOOLCHAIN_FILE=/custom.cmake", "-DCMAKE_BUILD_TYPE=Debug")
        )
        assert "-DCMAKE_BUILD_TYPE=Release" not in cmake_calls[-1]

        # Empty conanfile.py requirements skips install_consumer.
        (app_dir / "conanfile.py").write_text("requires = ()\n", encoding="utf-8")
        _build.configure(app)
        assert "-DCMAKE_BUILD_TYPE=Release" not in cmake_calls[-1]

        # Test ctest PATH augmentation with _conan_runtime_bin_dirs and no toolchain.
        monkeypatch.setattr(_build, "measures", lambda _p: False)
        _build.test(app, root)
        assert str(bin_dir.as_posix()) in ctest_envs[-1]["PATH"]

        # Missing conan_toolchain.cmake and empty settings cover remaining branches.
        (app_dir / "conanfile.py").write_text(
            'requires = ("acme-ffi-a/[^0.1.0]",)\n', encoding="utf-8"
        )
        monkeypatch.setattr(
            conan,
            "install_consumer",
            lambda *_a, **_k: {},
        )
        (
            app_dir
            / _build.GATE_BUILD_DIR
            / "conan"
            / "build"
            / "Release"
            / "generators"
            / "conan_toolchain.cmake"
        ).unlink()
        _build.configure(app)
        assert not any(
            arg.startswith("-DCMAKE_TOOLCHAIN_FILE=") for arg in cmake_calls[-1]
        )


def test_cmake_configure_compile_failures_and_empty_step_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.cmake import _build, _steps
    from livery.footman import Failed
    from livery.workshop._packages import Package
    from livery.workshop._sdk_host import bind_workshop_host
    from livery.workshop_sdk import ExecResult, SdkError, StepInput

    ws = tmp_path / "ws"
    pkg_dir = ws / "packages" / "lib"
    pkg_dir.mkdir(parents=True)
    (ws / "workshop.toml").write_text('[workspace]\nextensions = ["cmake"]\n')
    pkg = Package(pkg_dir, "packages/lib", "acme-lib", (), extensions=("cmake",))
    monkeypatch.setattr(_build, "toolchain_env", lambda: {"PATH": ""})

    with bind_workshop_host(ws, extension="cmake"):
        assert _steps.configure(StepInput(target="packages/lib")).status == "skipped"

        def _raise_sdk(*_a: object, **_kw: object) -> ExecResult:
            raise SdkError("missing", code="exec_failed")

        monkeypatch.setattr(_build, "_exec", _raise_sdk)
        with pytest.raises(Failed, match="cmake"):
            _build.configure(pkg)
        with pytest.raises(Failed, match="cmake"):
            _build.compile(pkg)

        monkeypatch.setattr(
            _build, "_exec", lambda *_a, **_kw: ExecResult(2, stderr=b"bad")
        )
        with pytest.raises(Failed, match="cmake configure failed"):
            _build.configure(pkg)
        with pytest.raises(Failed, match="cmake build failed"):
            _build.compile(pkg)
