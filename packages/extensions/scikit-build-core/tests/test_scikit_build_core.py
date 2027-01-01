"""Tests for livery-extensions-scikit-build-core."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

import livery.tools as tools
from livery.extensions.pytest._observer import RawReads
from livery.extensions.pytest._runner import _merge_extra_reads
from livery.extensions.scikit.build.core import _build, _ci, _editable, _tasks
from livery.footman import Context, Failed
from livery.footman import _registry as footman_registry
from livery.workshop import (
    JOB_BUILT_MEMBERS,
    Package,
    PhaseContext,
    answer,
    discover_packages,
)
from livery.workshop import _steps as registry
from livery.workshop._ci_generate import _actions_workflow, _facts
from livery.workshop._entry import entry_script
from livery.workshop._extensions import mount_extensions
from livery.workshop._phases import _Shared
from livery.workshop._queries import COMPILE_COMMANDS
from livery.workshop._sdk_host import (
    WorkshopSdkHost,
    bind_workshop_host,
    invoke_step_body,
)
from livery.workshop._templates import render_member
from livery.workshop_sdk import ExecRequest, ExecResult

ROOT_CONTRACT = """\
[workspace]
name = "demo"
namespace = "demo"
authors = [{ name = "Test Author", email = "test@example.com" }]
copyright-year = "2026"
extensions = ["python", "pytest", "scikit-build-core"]

[forge]
kind = "github"
owner = "acme"

[ci]
runners = ["ubuntu-latest"]
python-versions = ["3.11"]
"""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_workspace(tmp_path: Path, *, with_native: bool = True) -> Path:
    """Create a multi-package workspace with native-lib -> my-ext -> app + unrelated."""
    root = tmp_path / "ws"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _write(root / "workshop.toml", ROOT_CONTRACT)
    _write(
        root / "pyproject.toml",
        '[project]\nname = "demo"\nversion = "0.0.0"\n'
        '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
    )

    # Shared C++ headers + CMake library (python-cmake-library pattern)
    _write(
        root / "packages" / "native-lib" / "workshop.toml",
        '[scikit-build-core]\nkind = "library"\n',
    )
    _write(
        root / "packages" / "native-lib" / "pyproject.toml",
        '[project]\nname = "demo-native-lib"\nversion = "0.1.0"\n'
        '[build-system]\nrequires = ["scikit-build-core"]\n'
        'build-backend = "scikit_build_core.build"\n',
    )
    _write(
        root
        / "packages"
        / "native-lib"
        / "src"
        / "demo"
        / "native_lib"
        / "include"
        / "native_lib"
        / "math.hpp",
        "#pragma once\ninline int add(int a, int b) { return a + b; }\n",
    )
    _write(
        root
        / "packages"
        / "native-lib"
        / "src"
        / "demo"
        / "native_lib"
        / "cmake"
        / "native_libConfig.cmake",
        "# cmake config\n",
    )
    # Ignored directory inside native-lib must not be tracked
    _write(
        root / "packages" / "native-lib" / "build" / "ignored.hpp",
        "// ignored\n",
    )

    if with_native:
        _write(
            root / "packages" / "my-ext" / "workshop.toml",
            "[[depends]]\n"
            'path = "packages/native-lib"\n'
            'kind = "runtime"\n'
            'floor = "0.1.0"\n\n'
            "[scikit-build-core]\n"
            'wheel-platforms = ["ubuntu-latest", "macos-latest"]\n',
        )
        _write(
            root / "packages" / "my-ext" / "pyproject.toml",
            '[project]\nname = "demo-my-ext"\nversion = "0.1.0"\n'
            '[build-system]\nrequires = ["scikit-build-core"]\n'
            'build-backend = "scikit_build_core.build"\n',
        )
        _write(
            root / "packages" / "my-ext" / "CMakeLists.txt",
            "cmake_minimum_required(VERSION 3.24)\nproject(my_ext LANGUAGES CXX)\n",
        )
        _write(
            root / "packages" / "my-ext" / "src" / "demo" / "my_ext" / "_native.cpp",
            "int answer() { return 42; }\n",
        )
        _write(
            root / "packages" / "my-ext" / "src" / "demo" / "my_ext" / "__init__.py",
            '__version__ = "0.1.0"\n',
        )
        _write(
            root / "packages" / "my-ext" / "build" / "gen.cpp",
            "// ignored build artifact\n",
        )

        # Downstream pure-Python package depending on my-ext
        _write(
            root / "packages" / "app" / "workshop.toml",
            "[[depends]]\n"
            'path = "packages/my-ext"\n'
            'kind = "runtime"\n'
            'floor = "0.1.0"\n',
        )
        _write(
            root / "packages" / "app" / "pyproject.toml",
            '[project]\nname = "demo-app"\nversion = "0.1.0"\n',
        )

    _write(
        root / "packages" / "unrelated" / "pyproject.toml",
        '[project]\nname = "demo-unrelated"\nversion = "0.1.0"\n',
    )

    _git(root, "add", ".")
    _git(root, "commit", "-m", "chore: seed")
    return root


def _by_path(root: Path) -> dict[str, Package]:
    return {pkg.path: pkg for pkg in discover_packages(root)}


@pytest.fixture
def mounted_ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Mount scikit-build-core workspace and restore global extension state after."""
    root = _make_workspace(tmp_path, with_native=True)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    state = registry.snapshot()
    try:
        with (
            footman_registry.capture(),
            bind_workshop_host(root, extension="scikit-build-core"),
        ):
            mount_extensions(root)
            yield root
    finally:
        registry.restore(state)


def test_contract_readers_job_built_members_and_setup_skip(
    mounted_ws: Path,
) -> None:
    pkgs = _by_path(mounted_ws)
    native_lib = pkgs["packages/native-lib"]
    my_ext = pkgs["packages/my-ext"]
    unrelated = pkgs["packages/unrelated"]

    assert _ci.holds_scikit_build_core(my_ext)
    assert _ci.holds_scikit_build_core(native_lib)
    assert _ci.is_native_module(my_ext)
    assert not _ci.is_native_module(native_lib)
    assert _ci.declared_kind(my_ext) == "module"
    assert _ci.declared_kind(native_lib) == "library"
    assert not _ci.holds_scikit_build_core(unrelated)
    assert _ci.declared_wheel_platforms(my_ext) == ["ubuntu-latest", "macos-latest"]
    assert _ci.declared_wheel_platforms(native_lib) == []
    assert _ci.declared_wheel_platforms(unrelated) == []
    assert _ci.declared_wheel_builder(my_ext) == "cibuildwheel"
    assert _ci.declared_allow_pure_fallback(my_ext) is False
    assert (
        _ci.declared_wheel_builder(
            Package(
                path="packages/ghost",
                directory=mounted_ws / "packages" / "ghost",
                name="ghost",
                depends=(),
                extensions=("scikit-build-core",),
            )
        )
        == "cibuildwheel"
    )
    assert _ci.wheel_runners(mounted_ws) == ["ubuntu-latest", "macos-latest"]
    assert _ci.has_wheel_runners(mounted_ws) is True

    # job-built-members includes my-ext alone (not library or unrelated) and
    # defers its install in setup.sh.
    built = answer(mounted_ws, JOB_BUILT_MEMBERS)
    assert built == {"packages/my-ext": "scikit-build-wheels"}
    script = entry_script(mounted_ws)
    assert "--no-install-package demo-my-ext" in script
    assert "--no-install-package demo-native-lib" not in script
    assert "--no-install-package demo-unrelated" not in script

    # Release workflow includes scikit-build-wheels (no conan-cache) & publish collects.
    release_yml = _actions_workflow(
        _facts(mounted_ws), "fm", "release.yml", forge="github"
    )
    assert "scikit-build-wheels:" in release_yml
    assert "ci.run --trigger=release --job=scikit-build-wheels" in release_yml
    assert "needs: [build, scikit-build-wheels]" in release_yml
    assert "pattern: scikit-build-wheels*" in release_yml
    assert "runner.temp }}/conan" not in release_yml


def test_contract_validation_refusals_and_host_builder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_workspace(tmp_path, with_native=False)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    state = registry.snapshot()
    try:
        with (
            footman_registry.capture(),
            bind_workshop_host(root, extension="scikit-build-core"),
        ):
            mount_extensions(root)
            assert _ci.wheel_runners(root) == []
            assert _ci.has_wheel_runners(root) is False
            release_yml = _actions_workflow(
                _facts(root), "fm", "release.yml", forge="github"
            )
            assert "scikit-build-wheels" not in release_yml

            # Non-module declaring wheel-platforms refuses.
            unrelated_toml = root / "packages" / "unrelated" / "workshop.toml"
            unrelated_toml.write_text(
                '[scikit-build-core]\nwheel-platforms = ["ubuntu-latest"]\n',
                encoding="utf-8",
            )
            with pytest.raises(Failed, match="builds no scikit-build-core module"):
                _ci.declared_wheel_platforms(_by_path(root)["packages/unrelated"])

            # Invalid kind refuses via contract judge.
            bad = root / "packages" / "bad-ext" / "workshop.toml"
            _write(
                root / "packages" / "bad-ext" / "pyproject.toml",
                '[project]\nname = "bad-ext"\nversion = "0.1.0"\n'
                '[build-system]\nrequires = ["scikit-build-core"]\n'
                'build-backend = "scikit_build_core.build"\n',
            )
            _write(
                bad,
                '[scikit-build-core]\nkind = "bogus"\n',
            )
            with pytest.raises(Failed, match="takes one of module, library"):
                _ci.declared_kind(_by_path(root)["packages/bad-ext"])
            # Missing wheel-platforms on a scikit-build-core member refuses.
            bad.unlink()
            with pytest.raises(Failed, match="wheel-platforms is missing"):
                _ci.declared_wheel_platforms(_by_path(root)["packages/bad-ext"])

            # Empty wheel-platforms refuses.
            _write(
                bad,
                "[scikit-build-core]\nwheel-platforms = []\n",
            )
            with pytest.raises(Failed, match="non-empty list"):
                _ci.declared_wheel_platforms(_by_path(root)["packages/bad-ext"])

            # Blank runner label refuses.
            _write(
                bad,
                '[scikit-build-core]\nwheel-platforms = ["  "]\n',
            )
            with pytest.raises(Failed, match="is not a runner label"):
                _ci.declared_wheel_platforms(_by_path(root)["packages/bad-ext"])

            # Valid host builder + allow-pure-fallback, plus invalid builder refusal.
            _write(
                bad,
                '[scikit-build-core]\nwheel-platforms = ["ubuntu-latest"]\n'
                'wheel-builder = "host"\nallow-pure-fallback = true\n',
            )
            pkg = _by_path(root)["packages/bad-ext"]
            assert _ci.declared_wheel_builder(pkg) == "host"
            assert _ci.declared_allow_pure_fallback(pkg) is True

            _write(
                bad,
                '[scikit-build-core]\nwheel-platforms = ["ubuntu-latest"]\n'
                'wheel-builder = "bogus"\n',
            )
            with pytest.raises(Failed, match="takes one of cibuildwheel, host"):
                _ci.declared_wheel_builder(_by_path(root)["packages/bad-ext"])
    finally:
        registry.restore(state)


def test_build_wheels_cibuildwheel_host_and_pure_fallback(
    mounted_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkg = _by_path(mounted_ws)["packages/my-ext"]
    dist = pkg.directory / "dist"
    dist.mkdir(parents=True, exist_ok=True)

    # Empty dist fails.
    with pytest.raises(Failed, match="produced no wheel"):
        _build.assert_wheels_valid(pkg, dist)

    # Pure wheel fails by default, succeeds with allow_pure_fallback=True.
    pure_whl = dist / "demo_my_ext-0.1.0-py3-none-any.whl"
    pure_whl.write_bytes(b"whl")
    with pytest.raises(Failed, match="built a pure wheel"):
        _build.assert_wheels_valid(pkg, dist)
    _build.assert_wheels_valid(pkg, dist, allow_pure_fallback=True)
    assert "pure fallback wheel accepted" in capsys.readouterr().out
    pure_whl.unlink()

    # Platform-tagged wheel passes.
    plat_whl = dist / "demo_my_ext-0.1.0-cp314-cp314-macosx_14_0_arm64.whl"
    plat_whl.write_bytes(b"whl")
    _build.assert_wheels_valid(pkg, dist)

    # host_is_musl checks triple and /lib loader.
    assert isinstance(
        _build._musl_loader_present(),
        bool,  # pyright: ignore[reportPrivateUsage]
    )
    monkeypatch.setattr(sysconfig, "get_config_var", lambda _k: "x86_64-musl")
    assert _build.host_is_musl() is True
    monkeypatch.setattr(sysconfig, "get_config_var", lambda _k: "x86_64-gnu")
    monkeypatch.setattr(_build, "_musl_loader_present", lambda: False)
    assert _build.host_is_musl() is False

    # Fake uv tool calls for cibuildwheel, host, sdist, and error paths.
    calls: list[tuple[tuple[str, ...], dict[str, str]]] = []
    fail_on: set[str] = set()

    class _FakeUv:
        def opts(self, **kwargs: Any) -> Any:
            env = dict(kwargs.get("env") or {})

            def _call(*args: str) -> Any:
                calls.append((args, env))
                if args[0] == "tool" and "cibw" in fail_on:
                    return SimpleNamespace(code=1, stdout="cibw err", stderr="")
                if args[:2] == ("build", "--wheel") and "host" in fail_on:
                    return SimpleNamespace(code=1, stdout="host err", stderr="")
                if args[:2] == ("build", "--sdist") and "sdist" in fail_on:
                    return SimpleNamespace(code=1, stdout="sdist err", stderr="")
                out_dir = Path(args[-1])
                out_dir.mkdir(parents=True, exist_ok=True)
                if args[:2] == ("build", "--sdist"):
                    (out_dir / "demo_my_ext-0.1.0.tar.gz").write_bytes(b"sdist")
                elif "native-lib" in str(out_dir):
                    (out_dir / "demo_native_lib-0.1.0-py3-none-any.whl").write_bytes(
                        b"whl"
                    )
                else:
                    (
                        out_dir / "demo_my_ext-0.1.0-cp314-cp314-linux_x86_64.whl"
                    ).write_bytes(b"whl")
                return SimpleNamespace(code=0, stdout="", stderr="")

            return _call

    fake_uv = _FakeUv()
    monkeypatch.setattr(tools, "uv", fake_uv)
    orig_exec = WorkshopSdkHost.exec_tool

    def _intercept_uv(self: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
        if req.argv and req.argv[0] == "uv":
            res = fake_uv.opts(env=req.env)(*req.argv[1:])
            return ExecResult(
                res.code,
                res.stdout.encode("utf-8"),
                res.stderr.encode("utf-8"),
            )
        return orig_exec(self, req)

    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _intercept_uv)

    # cibuildwheel (default + one_host_wheel + epoch)
    env = _build.build_wheels(
        pkg, mounted_ws, dist, epoch=1700000000, one_host_wheel=True
    )
    assert env["SOURCE_DATE_EPOCH"] == "1700000000"
    assert env["CIBW_ARCHS"] == "native"
    assert calls[-1][0][:2] == ("tool", "run")

    # host builder builds planned pass interpreter (3.11 from python-versions)
    expected_311 = (
        sys.executable
        if sys.version_info[:2] == (3, 11)
        and sysconfig.get_config_var("Py_GIL_DISABLED") != 1
        else "3.11"
    )
    _build.build_wheels(pkg, mounted_ws, dist, builder="host")
    assert calls[-1][0][:4] == ("build", "--wheel", "--python", expected_311)

    # one_host_wheel pins the active interpreter so sys.executable is used directly
    _build.build_wheels(pkg, mounted_ws, dist, builder="host", one_host_wheel=True)
    assert calls[-1][0][:4] == ("build", "--wheel", "--python", sys.executable)

    from typing import cast

    # build_dist + invoke_step_body build()
    build_step = registry.StepRecord(
        step="scikit-build-core",
        phase="build",
        run=cast("Any", _build.build),
        scope="package",
        extension="scikit-build-core",
        isolated=True,
        reads=("epoch",),
        provides=(("python-distributions", "path"),),
    )
    shared = _Shared()
    ctx = PhaseContext(
        root=mounted_ws,
        package=pkg,
        step="build.scikit-build-core",
        phase="build",
        _steps={"build.scikit-build-core": build_step},
        _given={"build": {"epoch": 1700000000}},
        _shared=shared,
    )
    invoke_step_body(ctx, build_step, _build.build)
    assert ctx.result("python-distributions") == pkg.directory / "dist"
    assert (pkg.directory / "dist" / "demo_my_ext-0.1.0.tar.gz").is_file()

    # build_dist for a kind="library" support package builds pure host wheel + sdist.
    native_lib = _by_path(mounted_ws)["packages/native-lib"]
    lib_dist = _build.build_dist(native_lib, mounted_ws, epoch=1700000000)
    assert (lib_dist / "demo_native_lib-0.1.0-py3-none-any.whl").is_file()

    # Failure modes
    fail_on.add("cibw")
    with pytest.raises(Failed, match=r"cibuildwheel .* exited 1"):
        _build.build_wheels(pkg, mounted_ws, dist, builder="cibuildwheel")
    fail_on.clear()

    fail_on.add("host")
    with pytest.raises(Failed, match=r"uv build --wheel .* exited 1"):
        _build.build_wheels(pkg, mounted_ws, dist, builder="host")
    with pytest.raises(Failed, match=r"uv build --wheel .* exited 1"):
        _build.build_wheels(native_lib, mounted_ws, dist)
    fail_on.clear()

    fail_on.add("sdist")
    with pytest.raises(Failed, match=r"uv build --sdist .* exited 1"):
        _build.build_dist(pkg, mounted_ws)


def test_host_build_and_cli_task(
    mounted_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _tasks.cibw_build_set(["3.11", "3.14t"]) == "cp311-* cp314t-*"

    # Outside workspace refuses.
    monkeypatch.setattr(_tasks, "workspace_root", lambda: None)
    with pytest.raises(Failed, match="no workspace"):
        _tasks.scikit_build_core_wheels(Context())

    # Inside workspace sets CIBW_* on ctx.env and invokes host_build.
    seen_roots: list[Path] = []
    monkeypatch.setattr(_tasks, "workspace_root", lambda start=None: mounted_ws)
    monkeypatch.setattr(_ci, "host_build", lambda root: seen_roots.append(root))
    ctx = Context()
    with bind_workshop_host(mounted_ws, extension="scikit-build-core"):
        _tasks.scikit_build_core_wheels(ctx)
    assert seen_roots == [mounted_ws]
    assert ctx.env["CIBW_BUILD"] == "cp311-*"
    assert ctx.env["CIBW_SKIP"] == ""

    # host_build with no matching release members prints notice.
    monkeypatch.undo()
    monkeypatch.setattr(
        "livery.workshop._publish.discover_release", lambda _r, _ref: ()
    )
    with bind_workshop_host(mounted_ws, extension="scikit-build-core"):
        _ci.host_build(mounted_ws)
    assert "no scikit-build-core members in this release" in capsys.readouterr().out

    # host_build with a scikit-build-core member builds it and prints wheels.
    pkg = _by_path(mounted_ws)["packages/my-ext"]
    built_dist = pkg.directory / "dist"
    built_dist.mkdir(parents=True, exist_ok=True)
    (built_dist / "demo_my_ext-0.1.0-cp311-cp311-linux_x86_64.whl").write_bytes(b"w")
    monkeypatch.setattr(
        "livery.workshop._publish.discover_release",
        lambda _r, _ref: ((pkg, "0.1.0"),),
    )
    monkeypatch.setattr(
        "livery.workshop._lifecycle.build_release",
        lambda _p, _r, *, epoch: built_dist,
    )
    with bind_workshop_host(mounted_ws, extension="scikit-build-core"):
        _ci.host_build(mounted_ws)
    assert "demo-my-ext: demo_my_ext-0.1.0-cp311-cp311-linux_x86_64.whl" in (
        capsys.readouterr().out
    )


def test_editable_freshness_auto_rebuild_and_pytest_extra_reads(
    mounted_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pkgs = _by_path(mounted_ws)
    native_lib = pkgs["packages/native-lib"]
    my_ext = pkgs["packages/my-ext"]
    app = pkgs["packages/app"]
    unrelated = pkgs["packages/unrelated"]

    # Dependency closure & native inputs cross workspace package boundaries.
    closure = _editable.dependency_closure(mounted_ws, my_ext)
    assert [p.path for p in closure] == ["packages/my-ext", "packages/native-lib"]
    inputs = _editable.native_input_files(mounted_ws, my_ext)
    rels = [p.relative_to(mounted_ws).as_posix() for p in inputs]
    assert "packages/my-ext/CMakeLists.txt" in rels
    assert "packages/my-ext/src/demo/my_ext/_native.cpp" in rels
    assert "packages/native-lib/src/demo/native_lib/include/native_lib/math.hpp" in rels
    assert (
        "packages/native-lib/src/demo/native_lib/cmake/native_libConfig.cmake" in rels
    )
    assert all("/build/" not in rel for rel in rels)

    # Missing directory edge case.
    ghost = Package(
        path="packages/ghost",
        directory=mounted_ws / "packages" / "ghost",
        name="ghost",
        depends=(),
        extensions=(),
    )
    assert _editable.package_native_files(ghost) == ()
    assert _editable.compiled_extensions(ghost) == ()

    # Extra pytest reads attach to my-ext AND its downstream Python dependent app,
    # never to unrelated packages.
    assert _editable.extra_test_reads_provider(mounted_ws) == (
        _editable.extra_test_reads,
    )
    assert _editable.extra_test_reads(mounted_ws, unrelated) == ()
    ext_reads = _editable.extra_test_reads(mounted_ws, my_ext)
    app_reads = _editable.extra_test_reads(mounted_ws, app)
    assert ext_reads == app_reads
    assert "//packages/native-lib/src/demo/native_lib/include/native_lib/math.hpp" in (
        app_reads
    )
    assert "//packages/my-ext/src/demo/my_ext/_native.cpp" in app_reads

    # End-to-end check through pytest's _merge_extra_reads.
    raw = RawReads(
        files={}, absent=(), dirs={}, dists={}, native_tools=(), unrecorded=False
    )
    merged = _merge_extra_reads(
        raw, mounted_ws, "packages/app/tests/test_app.py", package=app
    )
    assert (
        "packages/native-lib/src/demo/native_lib/include/native_lib/math.hpp"
        in merged.files
    )
    assert "packages/my-ext/src/demo/my_ext/_native.cpp" in merged.files
    merged_unrelated = _merge_extra_reads(
        raw, mounted_ws, "packages/unrelated/tests/test_u.py", package=unrelated
    )
    assert "packages/my-ext/src/demo/my_ext/_native.cpp" not in merged_unrelated.files

    # 1. No binary present: stale unless allow_pure_fallback=True.
    reasons, _ = _editable.stale_reasons(mounted_ws, my_ext)
    assert reasons == ("no compiled extension binary found",)
    reasons_pure, _ = _editable.stale_reasons(
        mounted_ws, my_ext, allow_pure_fallback=True
    )
    assert reasons_pure == ()

    # 2. Compiled binary exists and is newer than all native inputs -> records
    # initial stamp cleanly without rebuilding!
    ignored_so = my_ext.directory / "build" / "ignored.so"
    ignored_so.write_bytes(b"\x7fELF")
    binary = my_ext.directory / "src" / "demo" / "my_ext" / "_native.cpython-314.so"
    binary.write_bytes(b"\x7fELF")
    future = max(p.stat().st_mtime for p in inputs) + 10.0
    os.utime(binary, (future, future))
    found_bins = _editable.compiled_extensions(my_ext)
    assert binary in found_bins and ignored_so not in found_bins
    reasons_fresh, _ = _editable.stale_reasons(mounted_ws, my_ext)
    assert reasons_fresh == ()

    # ensure_fresh is a no-op for kind="library" and when a module is fresh.
    editable_step = registry.steps_by_name()["build.scikit-build-core-editable"]
    invoke_step_body(
        PhaseContext(root=mounted_ws, package=native_lib),
        editable_step,
        _editable.ensure_fresh,
    )
    ctx = PhaseContext(root=mounted_ws, package=my_ext)
    invoke_step_body(ctx, editable_step, _editable.ensure_fresh)

    # 3. Corrupted stamp + binary older than edited sibling header -> detects stale.
    stamp = _editable._stamp_path(mounted_ws, my_ext)  # pyright: ignore[reportPrivateUsage]
    stamp.write_text("{not-json", encoding="utf-8")
    assert _editable._read_stamp(stamp) is None  # pyright: ignore[reportPrivateUsage]
    stamp.write_text("[]", encoding="utf-8")
    assert _editable._read_stamp(stamp) is None  # pyright: ignore[reportPrivateUsage]
    stamp.write_text(json.dumps({"python": 1, "inputs": []}), encoding="utf-8")
    assert _editable._read_stamp(stamp) is None  # pyright: ignore[reportPrivateUsage]
    stamp.unlink()

    header = (
        native_lib.directory
        / "src"
        / "demo"
        / "native_lib"
        / "include"
        / "native_lib"
        / "math.hpp"
    )
    header.write_text(
        "#pragma once\ninline int add(int a, int b) { return a + b + 1; }\n"
    )
    even_newer = future + 20.0
    os.utime(header, (even_newer, even_newer))
    older_reasons, _ = _editable.stale_reasons(mounted_ws, my_ext)
    assert any("math.hpp is newer than compiled binary" in r for r in older_reasons)

    # 4. Stamp-based change detection (changed file, removed file, python mismatch,
    # missing binary).
    _editable.write_stamp(
        mounted_ws, my_ext, _editable.native_fingerprint(mounted_ws, my_ext)
    )
    assert _editable.stale_reasons(mounted_ws, my_ext)[0] == ()

    extra_hdr = _write(
        native_lib.directory
        / "src"
        / "demo"
        / "native_lib"
        / "include"
        / "native_lib"
        / "extra.hpp",
        "#pragma once\n",
    )
    _editable.write_stamp(
        mounted_ws, my_ext, _editable.native_fingerprint(mounted_ws, my_ext)
    )
    extra_hdr.unlink()
    header.write_text(
        "#pragma once\ninline int add(int a, int b) { return a + b + 2; }\n"
    )
    stamp_data = json.loads(stamp.read_text("utf-8"))
    stamp_data["python"] = "/other/python"
    stamp.write_text(json.dumps(stamp_data), encoding="utf-8")
    binary.unlink()
    many_reasons, _ = _editable.stale_reasons(mounted_ws, my_ext)
    assert "active Python interpreter changed" in many_reasons
    assert "no compiled extension binary found" in many_reasons
    assert any("math.hpp changed" in r for r in many_reasons)
    assert any("extra.hpp removed" in r for r in many_reasons)

    # 5. auto-rebuild = false refuses loudly without rebuilding.
    monkeypatch.setattr(_editable, "_auto_rebuild_enabled", lambda *_a: False)
    with pytest.raises(Failed, match="editable native extension is stale"):
        invoke_step_body(ctx, editable_step, _editable.ensure_fresh)

    # 6. auto-rebuild = true runs uv sync --reinstall-package (with/without uv.lock).
    monkeypatch.setattr(_editable, "_auto_rebuild_enabled", lambda *_a: True)
    uv_calls: list[tuple[str, ...]] = []
    uv_code = [0]

    orig_exec_sync = WorkshopSdkHost.exec_tool

    def _fake_sync_exec(self: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
        if req.argv and req.argv[0] == "uv":
            uv_calls.append(req.argv[1:])
            binary.write_bytes(b"\x7fELF")
            return ExecResult(uv_code[0], b"sync out", b"")
        return orig_exec_sync(self, req)

    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _fake_sync_exec)
    invoke_step_body(ctx, editable_step, _editable.ensure_fresh)
    assert "--reinstall-package" in uv_calls[-1]
    assert "--locked" not in uv_calls[-1]
    out = capsys.readouterr().out
    assert "rebuilding demo-my-ext" in out and "(+1 more)" in out
    assert _editable.stale_reasons(mounted_ws, my_ext)[0] == ()

    # With uv.lock present, passes --locked; non-zero exit fails loudly.
    (mounted_ws / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    _editable.rebuild_editable(mounted_ws, my_ext)
    assert "--locked" in uv_calls[-1]
    uv_code[0] = 1
    with pytest.raises(Failed, match="rebuilding editable demo-my-ext exited 1"):
        _editable.rebuild_editable(mounted_ws, my_ext)

    # Also exercise importlib.metadata distribution scan path in compiled_extensions.
    dist_bin = my_ext.directory / "_dist_ext.pyd"
    dist_bin.write_bytes(b"MZ")

    class _FakeDist:
        files: ClassVar[list[Path]] = [
            Path("_dist_ext.pyd"),
            Path("missing.pyd"),
            Path("ignore.py"),
        ]

        def locate_file(self, entry: Path) -> Path:
            return my_ext.directory / entry

    monkeypatch.setattr(importlib.metadata, "distribution", lambda _name: _FakeDist())
    assert dist_bin in _editable.compiled_extensions(my_ext)
    assert sys.executable


def test_presets_create_scikit_build_module_and_python_cmake_library(
    mounted_ws: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.metadata
    import importlib.util

    # Enable cmake alongside scikit-build-core so python-cmake-library composes both.
    ws_toml = mounted_ws / "workshop.toml"
    ws_toml.write_text(
        ws_toml.read_text("utf-8").replace(
            '["python", "pytest", "scikit-build-core"]',
            '["cmake", "python", "pytest", "scikit-build-core"]',
        ),
        encoding="utf-8",
    )

    render_member(mounted_ws, "video-engine", "scikit-build-module")
    mod_dir = mounted_ws / "packages" / "video-engine"
    mod_pyproject = (mod_dir / "pyproject.toml").read_text("utf-8")
    assert "scikit-build-core" in mod_pyproject
    assert 'CMAKE_EXPORT_COMPILE_COMMANDS = "ON"' in mod_pyproject
    assert (mod_dir / "CMakeLists.txt").is_file()
    assert "Python_add_library(_native MODULE" in (
        mod_dir / "CMakeLists.txt"
    ).read_text("utf-8")
    assert (mod_dir / "src" / "demo" / "video" / "engine" / "_native.cpp").is_file()
    assert (mod_dir / "src" / "demo" / "video" / "engine" / "_native.pyi").is_file()
    assert (mod_dir / "src" / "demo" / "video" / "engine" / "__init__.py").is_file()
    assert (mod_dir / "tests" / "test_engine_package.py").is_file()
    assert "wheel-platforms" in (mod_dir / "workshop.toml").read_text("utf-8")
    # wheel_runners deduplicates labels shared across multiple modules.
    assert _ci.wheel_runners(mounted_ws) == [
        "ubuntu-latest",
        "macos-latest",
        "windows-latest",
    ]

    render_member(mounted_ws, "scanner-native", "python-cmake-library")
    lib_dir = mounted_ws / "packages" / "scanner-native"
    lib_pyproject = (lib_dir / "pyproject.toml").read_text("utf-8")
    assert "hatchling" in lib_pyproject
    assert "[tool.hatch.build.targets.wheel.force-include]" in lib_pyproject
    assert (lib_dir / "CMakeLists.txt").is_file()
    assert (lib_dir / "CMakePresets.json").is_file()
    assert (lib_dir / "include" / "native" / "native.hpp").is_file()
    assert (lib_dir / "cmake" / "nativeConfig.cmake").is_file()
    assert (lib_dir / "tests" / "test_native.cpp").is_file()
    assert (lib_dir / "tests" / "test_native_package.py").is_file()
    lib_contract = (lib_dir / "workshop.toml").read_text("utf-8")
    assert "extensions" not in lib_contract
    assert 'kind = "library"' in lib_contract

    # Editable checkout resolves include_dir() and cmake_dir() at the package root.
    real_version = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: "0.1.0" if name == "demo-scanner-native" else real_version(name),
    )
    init_path = lib_dir / "src" / "demo" / "scanner" / "native" / "__init__.py"
    spec = importlib.util.spec_from_file_location("_test_scanner_native", init_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.__version__ == importlib.metadata.version("demo-scanner-native")
    assert mod.include_dir() == (lib_dir / "include").resolve()
    assert mod.cmake_dir() == (lib_dir / "cmake").resolve()

    # Installed wheel layout (include/ and cmake/ beside __init__.py) wins directly.
    pkg_include = init_path.parent / "include"
    pkg_cmake = init_path.parent / "cmake"
    pkg_include.mkdir()
    pkg_cmake.mkdir()
    assert mod.include_dir() == pkg_include.resolve()
    assert mod.cmake_dir() == pkg_cmake.resolve()


def test_compile_commands_query_for_modules_and_libraries(mounted_ws: Path) -> None:
    by_member = {pkg.member: pkg for pkg in discover_packages(mounted_ws)}
    my_ext = by_member["my-ext"]
    native_lib = by_member["native-lib"]

    # Non-module library returns None (so cmake owns compile-commands when listed).
    assert _editable.compile_commands(native_lib) is None

    # Module without any build directory yet returns None.
    assert _editable.compile_commands(my_ext) is None
    assert answer(my_ext, COMPILE_COMMANDS) is None

    # Module with compile_commands.json under build/ or _skbuild/ returns the newest.
    older = _write(my_ext.directory / "_skbuild" / "compile_commands.json", "[]\n")
    newer = _write(
        my_ext.directory / "build" / "cp314-cp314" / "compile_commands.json", "[]\n"
    )
    os.utime(older, (1000.0, 1000.0))
    os.utime(newer, (2000.0, 2000.0))
    assert _editable.compile_commands(my_ext) == newer
    assert answer(my_ext, COMPILE_COMMANDS) == newer

    # When cmake is also listed on the package, scikit-build-core yields to cmake.
    with_cmake = Package(
        directory=my_ext.directory,
        path=my_ext.path,
        name=my_ext.name,
        depends=my_ext.depends,
        extensions=("cmake", *my_ext.extensions),
    )
    assert _editable.compile_commands(with_cmake) is None


def test_editable_build_runs_before_pytest() -> None:
    from livery.workshop._extensions import declaration

    decl = declaration("scikit-build-core")
    assert decl is not None
    assert decl.phases["build"][0].name == "build.scikit-build-core-editable"
    assert decl.phases["build"][0].before == ("test.pytest",)
