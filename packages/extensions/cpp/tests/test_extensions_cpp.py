"""The cpp extension: its distribution, its declaration, its answers and the compilers.

The refusals first: a workspace whose packages hold no cpp names no
compiler, a host that lacks one names it, and a package that lists cpp
alone has no release. Then its own distribution, the kit, the
categories it gives a package's paths, the answers a C or C++ package
gives, and the dev wheels of the loop.
"""

from __future__ import annotations

import importlib.metadata
import re
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop import _extensions
from livery.workshop._packages import Package
from livery.workshop.testing import CLAUSES, Clause

#: The root contract of a workspace here, which lists no extension.
ROOT_CONTRACT = '[workspace]\nname = "acme"\nnamespace = "acme"\n'


def skip_unless_installed(*extensions: str) -> None:
    """Skip the running test while an extension of *extensions* is not installed.

    The suite mounts extensions this distribution does not depend on:
    conan and nanobind, which require cpp, cmake, which conan's
    template lists, and python. A run of this wheel alone, as a release
    leg makes, installs none of them. The reason names each missing extension and
    the distribution that ships it.
    """
    missing = [
        name
        for name in dict.fromkeys(extensions)
        if not _extensions.ships_declaration(name)
    ]
    if missing:
        named = ", ".join(
            f"{name} ({_extensions.distribution_of(name)})" for name in missing
        )
        pytest.skip(f"not installed here: {named}")


def _floor_cut(requirement: str) -> str:
    """*requirement* with its floor's version written ``<floor>``.

    A release raises a floor on a member released beside it to that
    member's new version, so the value is the release's to move. The
    name, the floor's presence and the marker stay as the wheel wrote
    them.
    """
    return re.sub(r">=\s*\d[^\s,;]*,\s*<\s*\d[^\s,;]*", ">=<floor>", requirement)


def _workspace(root: Path, members: dict[str, str]) -> Path:
    """A workspace at *root* with a member of each contract, by its directory."""
    root.mkdir(parents=True)
    (root / "workshop.toml").write_text(ROOT_CONTRACT)
    for member, contract in members.items():
        (root / "packages" / member).mkdir(parents=True)
        (root / "packages" / member / "workshop.toml").write_text(contract)
    return root


def _package(directory: Path, name: str, *extensions: str) -> Package:
    """The package in *directory* named *name*, listing *extensions*."""
    return Package(
        directory=directory,
        path=f"packages/{directory.name}",
        name=name,
        depends=(),
        extensions=extensions,
    )


def _mount(root: Path) -> tuple[str, ...]:
    """Mount what *root*'s lists hold, as a verb there would; the names mounted."""
    from livery.footman import _registry as registry
    from livery.workshop._extensions import mount_extensions

    with registry.capture():
        return mount_extensions(root)


def _compiler_findings(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, str, str]]:
    """The host doctor's findings on compilers in *root*: what, found and fix."""
    from livery.workshop import _doctor

    monkeypatch.setattr(_doctor, "workspace_root", lambda start=None: root)
    return [
        (finding.what, finding.found, finding.fix)
        for finding in _doctor.host()
        if finding.what.startswith("host:")
    ]


# --- the refusals ---------------------------------------------------------------


def test_a_workspace_without_cpp_names_no_compiler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._env_tasks import missing_host_tools

    # A host on which no compiler resolves.
    monkeypatch.setattr("shutil.which", lambda *_args, **_kwargs: None)
    assert missing_host_tools(_workspace(tmp_path / "bare", {})) == ()
    skip_unless_installed("python")
    root = _workspace(
        tmp_path / "acme",
        {
            # python answers no host tool, and a member listing nothing
            # holds no extension to answer one.
            "plain": 'name = "acme-plain"\n',
        },
    )
    (root / "workshop.toml").write_text(ROOT_CONTRACT + 'extensions = ["python"]\n')
    echo = root / "packages" / "echo"
    echo.mkdir(parents=True)
    (echo / "pyproject.toml").write_text('[project]\nname = "acme-echo"\n')
    assert missing_host_tools(root) == ()
    assert _compiler_findings(root, monkeypatch) == [
        ("host: every compiler the workspace's packages need is present", "", "")
    ]


def test_a_missing_compiler_is_named_for_a_package_holding_cpp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.workshop import _env_tasks
    from livery.workshop._packages import discover_packages
    from livery.workshop._queries import HOST_TOOLS, answer

    root = _workspace(tmp_path / "acme", {"lib": 'name = "acme-lib"\n'})
    (root / "workshop.toml").write_text(ROOT_CONTRACT + 'extensions = ["cpp"]\n')
    (root / "packages" / "lib" / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
    )
    assert {
        package.member: answer(package, HOST_TOOLS)
        for package in discover_packages(root)
    } == {"lib": ("cc", "c++")}
    # A host that resolves cc and lacks c++: c++ is named, once.
    monkeypatch.setattr(
        "shutil.which",
        lambda tool, *_args, **_kwargs: None if tool == "c++" else f"/usr/bin/{tool}",
    )
    assert _env_tasks.missing_host_tools(root) == ("c++",)
    assert _compiler_findings(root, monkeypatch) == [
        (
            "host: c++",
            "MISSING, a compiler the workspace's packages need",
            "install the platform toolchain",
        )
    ]
    # fm env.check names it among the problems that make it red.
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr(_env_tasks, "tool_profile", lambda _root: ())
    assert _env_tasks.env_check() == 1
    assert "  c++: MISSING (a host compiler; " in capsys.readouterr().out


def test_a_package_listing_conan_holds_cpp_and_needs_its_compilers(
    tmp_path: Path,
) -> None:
    from livery.workshop._packages import discover_packages
    from livery.workshop._queries import HOST_TOOLS, answer

    skip_unless_installed("conan")
    root = _workspace(tmp_path / "acme", {})
    (root / "workshop.toml").write_text(ROOT_CONTRACT + 'extensions = ["conan"]\n')
    recipe = root / "packages" / "recipe"
    recipe.mkdir(parents=True)
    (recipe / "conanfile.py").write_text('name = "acme-recipe"\nversion = "0.1.0"\n')
    (package,) = discover_packages(root)
    assert answer(package, HOST_TOOLS) == ("cc", "c++")


def test_a_package_listing_cpp_alone_has_no_release(tmp_path: Path) -> None:
    from livery.workshop import _lifecycle, build_release
    from livery.workshop._registries import RegistryTarget

    # cpp names a package's files and adds no step to any phase, so the
    # release train has nothing to run for a package that holds it alone.
    package = _package(tmp_path / "packages" / "lib", "acme-lib", "cpp")
    runs = {
        "build": lambda: build_release(package, tmp_path),
        "stamp": lambda: _lifecycle.stamp(package, tmp_path, "1.0.0"),
        "publish": lambda: _lifecycle.publish(
            package,
            tmp_path,
            version="1.0.0",
            target=RegistryTarget(kind="python", url="idx"),
        ),
        "verify": lambda: _lifecycle.verify(
            package,
            tmp_path,
            tree=tmp_path,
            version="1.0.0",
            python="3.14",
            index="",
            extras="",
        ),
    }
    for phase, run in runs.items():
        with pytest.raises(Failed) as refused:
            run()
        assert str(refused.value) == (
            f"packages/lib: its extensions (cpp) add no step to the {phase} phase,"
            " so the release has nothing to run there. List the extension whose"
            f" steps serve the {phase} phase"
        )
    # Nor does it read a version from the package's manifests.
    with pytest.raises(Failed) as refused:
        _lifecycle.current_version(package)
    assert str(refused.value) == (
        "packages/lib: its extensions (cpp) answer no current-version: none of"
        " them reads a version from the package's manifests, so the release"
        " train has no version to read or stamp. List the extension whose"
        " manifest carries the version"
    )


# --- its own distribution -----------------------------------------------------


def test_its_own_distribution_ships_cpp_and_the_workshop_wheel_none() -> None:
    from livery.workshop._extensions import declaration, shipping_distribution

    ours = {
        (entry.group, entry.name, entry.value)
        for entry in importlib.metadata.distribution(
            "livery-extensions-cpp"
        ).entry_points
    }
    assert ours == {("workshop.extensions", "cpp", "livery.extensions.cpp")}
    theirs = importlib.metadata.distribution("livery-workshop").entry_points
    assert [
        entry.name
        for entry in theirs
        if entry.value.startswith("livery.extensions.cpp")
    ] == []
    shipped = shipping_distribution("livery.extensions.cpp")
    assert shipped is not None and shipped.name == "livery-extensions-cpp"
    # At runtime it requires the workshop SDK alone; its suite reads
    # footman and workshop beside it. Each carries a floor.
    required = importlib.metadata.requires("livery-extensions-cpp") or []
    assert [_floor_cut(line) for line in required] == [
        "livery-workshop-sdk>=<floor>",
        "livery-footman>=<floor> ; extra == 'test'",
        "livery-workshop>=<floor> ; extra == 'test'",
    ]
    declared = declaration("cpp")
    assert declared is not None
    assert declared.requires == ()
    assert declared.plugin == ""


def test_a_package_listing_cpp_mounts_it(tmp_path: Path) -> None:
    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["cpp"]\n')
    assert _mount(tmp_path) == ("cpp",)
    # With python beside it, in composition order, whatever the list's.
    skip_unless_installed("python")
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python", "cpp"]\n'
    )
    assert _mount(tmp_path) == ("cpp", "python")


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_cpp_conforms(clause: Clause, tmp_path: Path) -> None:
    from livery.workshop._steps import StepRecord, steps_by_name
    from livery.workshop.testing import Subject

    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["cpp"]\n')
    _mount(tmp_path)
    # cpp registers no step: it answers queries and gives a package's
    # paths their categories.
    steps: tuple[StepRecord, ...] = tuple(
        record for record in steps_by_name().values() if record.extension == "cpp"
    )
    assert steps == ()
    subject = Subject("livery.extensions.cpp", sets=(("cpp",),))
    assert clause.judge(subject) == []


# --- a package's files ------------------------------------------------------------


def test_the_cpp_kind_classifies_tests_support_source_and_configuration(
    tmp_path: Path,
) -> None:
    from livery.workshop._categories import (
        CONFIGURATION,
        SOURCE,
        TEST,
        TEST_SUPPORT,
        category_of,
    )

    package = _package(tmp_path / "packages" / "native", "acme-native", "cpp")

    def category(path: str) -> str:
        return category_of(package, path).name

    assert category("tests/test_native.cpp") == TEST
    assert category("tests/geometry_test.c") == TEST
    assert category("tests/helpers.hpp") == TEST_SUPPORT
    assert category("tests/CMakeLists.txt") == TEST_SUPPORT
    assert category("src/native.cpp") == SOURCE
    assert category("include/acme/native.hpp") == SOURCE
    # The base's own table calls the rest configuration.
    assert category("CMakeLists.txt") == CONFIGURATION
    assert category("conanfile.py") == CONFIGURATION
    assert category_of(package, "src/native.cpp").supplier == "cpp"


def test_a_package_listing_cmake_and_conan_is_categorised_by_cpp_s_table(
    tmp_path: Path,
) -> None:
    """Conan requires cpp, so a package listing cmake and conan reads cpp's table."""
    from livery.workshop._categories import category_of

    skip_unless_installed("conan")
    listing = _package(tmp_path / "packages" / "lib", "acme-lib", "cmake", "conan")
    expected = {
        "tests/test_geometry.cpp": "test",
        "tests/geometry_test.c": "test",
        "tests/CMakeLists.txt": "test-support",
        "src/geometry.cpp": "source",
        "include/acme/geometry.h": "source",
        "conanfile.py": "configuration",
        "docs/index.md": "prose",
    }
    found = {path: category_of(listing, path).name for path in expected}
    assert found == expected
    assert category_of(listing, "src/geometry.cpp").supplier == "cpp"


# --- the answers ----------------------------------------------------------------


def test_a_c_or_cpp_package_names_no_module(tmp_path: Path) -> None:
    from livery.workshop import _lifecycle
    from livery.workshop._queries import PUBLIC_MODULES, answer

    # Other packages reach C or C++ code through headers and libraries,
    # never an import path.
    package = _package(tmp_path / "packages" / "lib", "acme-lib", "cpp")
    assert _lifecycle.module_roots(package) == ()
    assert answer(package, PUBLIC_MODULES) == ()
    assert _lifecycle.references(package) == ()


# --- the loop -------------------------------------------------------------------


def test_cpp_public_exports_and_windows_msvc_toolchain_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`livery.extensions.cpp` exports `toolchain_env` and `vswhere_path` cleanly."""
    import subprocess

    import livery.extensions.cpp as cpp
    from livery.extensions.cpp import _toolchain
    from livery.workshop_sdk import ExecResult, SdkError, bind_host
    from livery.workshop_sdk.testing import MemoryHost

    assert cpp.__version__
    assert set(cpp.__all__) == {
        "__version__",
        "cxx_stdlib",
        "toolchain_env",
        "vswhere_path",
    }
    assert callable(cpp.cxx_stdlib)
    assert callable(cpp.toolchain_env)
    assert callable(cpp.vswhere_path)
    assert not hasattr(cpp, "nope")

    # cxx_stdlib derives C++ runtime library from libcxx, target triple, or host.
    assert cpp.cxx_stdlib(libcxx="libc++") == "c++"
    assert cpp.cxx_stdlib(libcxx="libstdc++11") == "stdc++"
    assert cpp.cxx_stdlib("aarch64-apple-darwin") == "c++"
    assert cpp.cxx_stdlib("x86_64-unknown-linux-gnu") == "stdc++"
    assert cpp.cxx_stdlib("x86_64-pc-windows-msvc") == ""
    assert cpp.cxx_stdlib("x86_64-pc-windows-gnu") == "stdc++"
    assert cpp.cxx_stdlib("wasm32-wasip2") == ""

    import sys

    monkeypatch.setattr(sys, "platform", "darwin")
    assert cpp.cxx_stdlib() == "c++"
    monkeypatch.setattr(sys, "platform", "win32")
    assert cpp.cxx_stdlib() == ""
    monkeypatch.setattr(sys, "platform", "linux")
    assert cpp.cxx_stdlib() == "stdc++"
    monkeypatch.setattr(sys, "platform", "freebsd14")
    assert cpp.cxx_stdlib() == ""
    monkeypatch.undo()

    # Real platform branch before monkeypatching _on_windows.
    _toolchain._cached_msvc_env.cache_clear()
    monkeypatch.setenv("CXX", "c++")
    assert cpp.toolchain_env()["CXX"] == "c++"

    # Off Windows (or when CXX is already set), toolchain_env returns os.environ copy.
    _toolchain._cached_msvc_env.cache_clear()
    monkeypatch.setattr(_toolchain, "_on_windows", lambda: False)
    env_posix = cpp.toolchain_env()
    assert isinstance(env_posix, dict)

    _toolchain._cached_msvc_env.cache_clear()
    monkeypatch.setattr(_toolchain, "_on_windows", lambda: True)
    monkeypatch.setenv("CXX", "clang++")
    assert cpp.toolchain_env()["CXX"] == "clang++"

    # On Windows without CXX: cl already on PATH skips vswhere.
    monkeypatch.delenv("CXX", raising=False)
    _toolchain._cached_msvc_env.cache_clear()
    monkeypatch.setattr(
        "shutil.which",
        lambda name, path=None: "C:/VC/cl.exe" if name == "cl" else None,
    )
    entered_cl = cpp.toolchain_env()
    assert entered_cl["CXX"] == "cl" and entered_cl["CC"]

    # vswhere_path honours PROGRAMFILES(X86), ProgramFiles(x86), and fallback.
    assert "pf1" in str(cpp.vswhere_path({"PROGRAMFILES(X86)": str(tmp_path / "pf1")}))
    assert "pf2" in str(cpp.vswhere_path({"ProgramFiles(x86)": str(tmp_path / "pf2")}))
    assert "Program Files (x86)" in str(cpp.vswhere_path({}))

    # Missing vswhere.exe refuses naming vswhere.
    monkeypatch.setattr("shutil.which", lambda *_a, **_k: None)
    monkeypatch.setenv("PROGRAMFILES(X86)", str(tmp_path / "missing-pf"))
    _toolchain._cached_msvc_env.cache_clear()
    with pytest.raises(SdkError, match="vswhere"):
        cpp.toolchain_env()

    # Create vswhere.exe; test vswhere OSError/empty output refusal.
    vswhere = cpp.vswhere_path({"PROGRAMFILES(X86)": str(tmp_path / "pf")})
    vswhere.parent.mkdir(parents=True)
    vswhere.write_text("", encoding="utf-8")
    monkeypatch.setenv("PROGRAMFILES(X86)", str(tmp_path / "pf"))

    def raise_oserror(*_a: object, **_k: object) -> object:
        raise OSError("spawn failed")

    monkeypatch.setattr(subprocess, "run", raise_oserror)
    _toolchain._cached_msvc_env.cache_clear()
    with pytest.raises(SdkError, match="no Visual Studio installation"):
        cpp.toolchain_env()

    # Bound host path in _run_probe (both success and SdkError).
    fake_host = MemoryHost(
        exec_handler=lambda req: (
            ExecResult(exit_code=0, stdout=b"/bound/clang\n")
            if req.argv[0] == "clang"
            else (_ for _ in ()).throw(SdkError("denied", code="tool_denied"))
        )
    )
    with bind_host(fake_host):
        assert (
            _toolchain._first_line(["clang", "-print-resource-dir"]) == "/bound/clang"
        )
        assert _toolchain._first_line(["denied-bin"]) == ""

    # vswhere succeeds, cmd.exe raises OSError -> missing VCTOOLSINSTALLDIR refusal.
    vs_root = tmp_path / "VS"

    def run_cmd_fails(
        argv: list[str], **_k: object
    ) -> subprocess.CompletedProcess[str]:
        if Path(argv[0]).name == "vswhere.exe":
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"{vs_root}\n", stderr=""
            )
        raise OSError("cmd failed")

    monkeypatch.setattr(subprocess, "run", run_cmd_fails)
    _toolchain._cached_msvc_env.cache_clear()
    with pytest.raises(SdkError, match="VCToolsInstallDir"):
        cpp.toolchain_env()

    # vswhere + cmd.exe succeed (including blank/hidden cmd lines) -> entered env!
    # Cache stores only the vcvars delta so later CONAN_HOME/PATH changes stay intact.
    def run_ok(argv: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
        if Path(argv[0]).name == "vswhere.exe":
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"{vs_root}\n", stderr=""
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=(
                "=C:=C:\\\n"
                "NOSEP\n"
                "CONAN_HOME=/first\n"
                "VCToolsInstallDir=C:\\VS\\VC\n"
                "PATH=/vs/bin\n"
            ),
            stderr="",
        )

    monkeypatch.setenv("CONAN_HOME", "/first")
    monkeypatch.setenv("PATH", "/existing")
    monkeypatch.setattr(subprocess, "run", run_ok)
    _toolchain._cached_msvc_env.cache_clear()
    entered_vs = cpp.toolchain_env()
    assert entered_vs["VCTOOLSINSTALLDIR"] == "C:\\VS\\VC"
    assert entered_vs["CC"] == "cl" and entered_vs["CXX"] == "cl"
    assert entered_vs["PATH"].startswith("/vs/bin")
    assert "/existing" in entered_vs["PATH"]
    assert entered_vs["CONAN_HOME"] == "/first"

    monkeypatch.setenv("CONAN_HOME", "/second")
    monkeypatch.setenv("PATH", "/vs/bin")
    entered_again = cpp.toolchain_env()
    assert entered_again["CONAN_HOME"] == "/second"
    assert entered_again["PATH"] == "/vs/bin"

    # Empty msvc_paths delta leaves current PATH untouched.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_k: (
            subprocess.CompletedProcess(argv, 0, stdout=f"{vs_root}\n", stderr="")
            if Path(argv[0]).name == "vswhere.exe"
            else subprocess.CompletedProcess(
                argv,
                0,
                stdout="VCToolsInstallDir=C:\\VS\\VC\nPATH=/same\n",
                stderr="",
            )
        ),
    )
    monkeypatch.setenv("PATH", "/same")
    _toolchain._cached_msvc_env.cache_clear()
    assert cpp.toolchain_env()["PATH"] == "/same"
    _toolchain._cached_msvc_env.cache_clear()


def test_cpp_interface_part_rules_and_piece_digesters(tmp_path: Path) -> None:
    from livery.extensions.cpp import _language
    from livery.workshop import discover_packages
    from livery.workshop._footprint import digest_piece
    from livery.workshop._graph import build_repository_graph
    from livery.workshop_sdk import (
        PART_INTERFACE,
        PART_SOURCE,
        PART_TESTS,
        Edge,
        node_id,
    )

    root = _workspace(
        tmp_path / "cpp-ws",
        {
            "core": 'name = "acme-core"\n',
            "app": 'name = "acme-app"\n',
        },
    )
    (root / "workshop.toml").write_text(ROOT_CONTRACT + 'extensions = ["cpp"]\n')
    pkgs = (
        Package(
            root / "packages" / "core",
            "packages/core",
            "acme-core",
            (),
            extensions=("cpp",),
        ),
        Package(
            root / "packages" / "app",
            "packages/app",
            "acme-app",
            (Edge("packages/core", "runtime", ""),),
            extensions=("cpp",),
        ),
    )
    graph = build_repository_graph(root, pkgs)
    assert graph.locate("packages/core/include/core.hpp") == node_id(
        "packages/core", PART_INTERFACE
    )
    assert graph.locate("packages/core/src/helper.h") == node_id(
        "packages/core", PART_INTERFACE
    )
    assert graph.locate("packages/core/src/core.cpp") == node_id(
        "packages/core", PART_SOURCE
    )
    assert graph.locate("packages/core/tests/test_core.cpp") == node_id(
        "packages/core", PART_TESTS
    )
    static_reach = graph.reach(node_id("packages/app", PART_SOURCE), purpose="static")
    assert node_id("packages/core", PART_INTERFACE) in static_reach
    assert node_id("packages/core", PART_SOURCE) not in static_reach

    digesters = _language.piece_digesters(root)
    assert ".cpp" in digesters and ".hpp" in digesters

    # Editing a .cpp body keeps its "interface" piece identical while moving "source".
    cpp_v1 = b"int f() { return 1; }\n"
    cpp_v2 = b"int f() { return 2; }\n"
    assert digest_piece(
        root, "src/core.cpp", "interface", content=cpp_v1, digesters=digesters
    ) == digest_piece(
        root, "src/core.cpp", "interface", content=cpp_v2, digesters=digesters
    )
    assert digest_piece(
        root, "src/core.cpp", "source", content=cpp_v1, digesters=digesters
    ) != digest_piece(
        root, "src/core.cpp", "source", content=cpp_v2, digesters=digesters
    )

    # Header comment-only edits keep "interface" identical; declaration edits move it.
    hdr_v1 = b'int f(); // old\nconst char* s = "// keep \\"x\\"";\n/* a */\n'
    hdr_v2 = b'int f(); // new   \nconst char* s = "// keep \\"x\\"";\n/* c */\n'
    hdr_v3 = b"double f();\n"
    assert digest_piece(
        root, "include/core.hpp", "interface", content=hdr_v1, digesters=digesters
    ) == digest_piece(
        root, "include/core.hpp", "interface", content=hdr_v2, digesters=digesters
    )
    assert digest_piece(
        root, "include/core.hpp", "interface", content=hdr_v1, digesters=digesters
    ) != digest_piece(
        root, "include/core.hpp", "interface", content=hdr_v3, digesters=digesters
    )
    assert digest_piece(
        root, "include/core.hpp", "source", content=hdr_v1, digesters=digesters
    ) != digest_piece(
        root, "include/core.hpp", "source", content=hdr_v2, digesters=digesters
    )
    assert _language.strip_c_comments(b"char c = '\\''; /* unterminated") == (
        b"char c = '\\'';"
    )
    assert _language.strip_c_comments(b'/* line1\nline2 */int x;\n"unterm') == (
        b'\nint x;\n"unterm'
    )
    assert discover_packages(root)


def test_clang_extra_args_and_toolchain_arguments_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sys

    from livery.extensions.cpp import _toolchain
    from livery.workshop import Package

    pkg = Package(
        directory=tmp_path / "packages" / "native",
        path="packages/native",
        name="acme-native",
        depends=(),
        extensions=("cpp",),
    )

    assert _toolchain._first_line(["no-such-program-anywhere"]) == ""
    asked = [sys.executable, "-c", "print('first'); print('second')"]
    assert _toolchain._first_line(asked) == "first"

    from livery.workshop_sdk import PackageInfo

    pkg_info = PackageInfo(path=pkg.path, name=pkg.name, version="0.1.0")
    monkeypatch.setattr(_toolchain, "_first_line", lambda argv: "")
    assert _toolchain.toolchain_arguments() == (
        [],
        "no compiler here answers where its builtin headers are",
    )
    assert _toolchain.clang_extra_args(pkg_info) is None
    assert "acme-native: skips, no compiler here" in capsys.readouterr().out

    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(
        _toolchain,
        "_first_line",
        lambda argv: "/opt/clang/include" if "clang" in argv else "",
    )
    assert _toolchain.toolchain_arguments() == (
        [],
        "xcrun names no SDK, where this platform keeps its headers",
    )

    monkeypatch.setattr(
        _toolchain,
        "_first_line",
        lambda argv: "/sdk" if argv[0] == "xcrun" else "/res",
    )
    assert _toolchain.toolchain_arguments() == (
        ["--extra-arg=-resource-dir=/res", "--extra-arg=-isysroot/sdk"],
        "",
    )
    assert _toolchain.clang_extra_args(pkg_info) == (
        "--extra-arg=-resource-dir=/res",
        "--extra-arg=-isysroot/sdk",
    )

    monkeypatch.setattr("sys.platform", "linux")
    assert _toolchain.toolchain_arguments() == (["--extra-arg=-resource-dir=/res"], "")
