"""Regression tests for Phase P5 generic CI caching and sync deferral."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from workshop_installed import skip_unless_installed


def _write_pkg_extension(
    package: Path, name: str, declaration: str
) -> tuple[str, Path]:
    """Write a synthetic extension package and return its entry-point spec."""
    pkg = package / name
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "_steps.py").write_text("def run(ctx):\n    pass\n", encoding="utf-8")
    (pkg / "extension.toml").write_text(declaration, encoding="utf-8")
    return f"{name}", pkg


def test_before_venv_declaration_parses_defaults_and_refuses_non_sync_phases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """before-venv defaults to False, parses on sync, and refuses other phases."""
    from livery.workshop._declaration import DeclarationError, read

    monkeypatch.syspath_prepend(str(tmp_path))
    spec_ok, _ = _write_pkg_extension(
        tmp_path,
        "acme_sync_ext",
        """\
[extension]
api-version = 1

[phases.sync.early]
main = "acme_sync_ext._steps:run"
before-venv = true

[phases.sync.late]
main = "acme_sync_ext._steps:run"
""",
    )
    declared = read("acme-sync", spec_ok)
    assert declared is not None
    by_name = {rec.name: rec for rec in declared.phases["sync"]}
    assert by_name["sync.early"].before_venv is True
    assert by_name["sync.late"].before_venv is False

    spec_bad, _ = _write_pkg_extension(
        tmp_path,
        "acme_bad_ext",
        """\
[extension]
api-version = 1

[phases.lint.check]
main = "acme_bad_ext._steps:run"
before-venv = true
""",
    )
    with pytest.raises(DeclarationError, match="before-venv"):
        read("acme-bad", spec_bad)


def test_conan_and_astro_declare_expected_before_venv_flags() -> None:
    """Conan declares before-venv = true while astro defaults to False."""
    skip_unless_installed("conan", "astro")
    from livery.workshop._extensions import installed_declaration

    conan_decl = installed_declaration("conan")
    astro_decl = installed_declaration("astro")
    assert conan_decl is not None and astro_decl is not None
    conan_sync = {rec.name: rec for rec in conan_decl.phases.get("sync", ())}
    astro_sync = {rec.name: rec for rec in astro_decl.phases.get("sync", ())}
    assert conan_sync["sync.conan"].before_venv is True
    assert astro_sync["sync.astro"].before_venv is False


def test_before_venv_sync_filters_and_walk_steps_runs_deferred_sync_on_demand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deferred sync steps skip in --before-venv and run only for active units."""
    from livery.workshop._lifecycle import sync as sync_phase
    from livery.workshop._packages import Package
    from livery.workshop._phases import (
        PhaseContext,
        reset_deferred_sync,
        walk_steps,
    )
    from livery.workshop._steps import (
        StepRecord,
        register_step,
        restore,
        snapshot,
    )

    root = tmp_path / "ws"
    (root / "packages" / "site_a").mkdir(parents=True)
    (root / "packages" / "site_b").mkdir(parents=True)
    (root / "packages" / "py_lib").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )

    site_a = Package(
        name="site-a",
        path="packages/site_a",
        directory=root / "packages" / "site_a",
        depends=(),
        extensions=("webext",),
    )
    site_b = Package(
        name="site-b",
        path="packages/site_b",
        directory=root / "packages" / "site_b",
        depends=(),
        extensions=("webext",),
    )
    py_lib = Package(
        name="py-lib",
        path="packages/py_lib",
        directory=root / "packages" / "py_lib",
        depends=(),
        extensions=("pyext",),
    )

    ran: list[tuple[str, str]] = []

    def early_fn(ctx: PhaseContext) -> None:
        ran.append(("sync.early", "."))

    def late_fn(ctx: PhaseContext) -> None:
        ran.append(("sync.late", ctx.member.path))

    def build_web_fn(ctx: PhaseContext) -> None:
        ran.append(("build.web", ctx.member.path))

    def lint_py_fn(ctx: PhaseContext) -> None:
        ran.append(("lint.py", ctx.member.path))

    early_step = StepRecord(
        step="early",
        phase="sync",
        run=early_fn,
        extension="nativeext",
        before_venv=True,
    )
    late_step = StepRecord(
        step="late",
        phase="sync",
        run=late_fn,
        scope="package",
        extensions=("webext",),
        extension="webext",
        before_venv=False,
    )
    build_web_step = StepRecord(
        step="web",
        phase="build",
        run=build_web_fn,
        scope="package",
        extensions=("webext",),
        extension="webext",
    )
    lint_py_step = StepRecord(
        step="py",
        phase="lint",
        run=lint_py_fn,
        scope="package",
        extensions=("pyext",),
        extension="pyext",
    )

    saved = snapshot()
    reset_deferred_sync()
    try:
        register_step(early_step)
        register_step(late_step)

        # 1. before_venv=True runs only sync.early, skipping sync.late.
        sync_phase((site_a, site_b, py_lib), root, before_venv=True)
        assert ran == [("sync.early", ".")]

        # 2. With WORKSHOP_DEFERRED_SYNC=1, running an unrelated extension
        #    step (lint.py on py_lib) must NOT trigger sync.late.
        ran.clear()
        monkeypatch.setenv("WORKSHOP_DEFERRED_SYNC", "1")
        py_ctx = PhaseContext(root=root, packages=(py_lib,), phase="lint")
        walk_steps(py_ctx, (lint_py_step,))
        assert ran == [("lint.py", "packages/py_lib")]

        # 3. Running build.web with site_a proved-skipped must NOT trigger
        #    sync.late for site_a, and must trigger sync.late ONLY for site_b.
        ran.clear()
        web_ctx = PhaseContext(root=root, packages=(site_a, site_b), phase="build")
        walk_steps(
            web_ctx,
            (build_web_step,),
            skip_units=frozenset({"build.web@packages/site_a"}),
        )
        assert ran == [
            ("sync.late", "packages/site_b"),
            ("build.web", "packages/site_b"),
        ]

        # 4. A second walk on site_b in the same process does not re-run sync.late.
        ran.clear()
        walk_steps(
            PhaseContext(root=root, packages=(site_b,), phase="build"),
            (build_web_step,),
        )
        assert ran == [("build.web", "packages/site_b")]

        # 5. A package with [[depends]] on another package holding the same
        #    extension triggers deferred sync on its dependency as well.
        from livery.workshop._packages import Edge

        (root / "packages" / "site_dep").mkdir(parents=True)
        (root / "packages" / "site_child").mkdir(parents=True)
        site_dep = Package(
            name="site-dep",
            path="packages/site_dep",
            directory=root / "packages" / "site_dep",
            depends=(),
            extensions=("webext",),
        )
        site_child = Package(
            name="site-child",
            path="packages/site_child",
            directory=root / "packages" / "site_child",
            depends=(Edge(path="packages/site_dep", kind="tool", floor=""),),
            extensions=("webext",),
        )
        ran.clear()
        walk_steps(
            PhaseContext(
                root=root,
                packages=(site_dep, site_child),
                subset=(site_child,),
                phase="build",
            ),
            (build_web_step,),
        )
        assert ("sync.late", "packages/site_dep") in ran
        assert ("sync.late", "packages/site_child") in ran
        assert ran[-1] == ("build.web", "packages/site_child")
    finally:
        reset_deferred_sync()
        restore(saved)


def test_setup_sh_and_runner_placements_carry_p5_sync_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """setup.sh passes --before-venv / --tools on CI and persists envs."""
    from livery.workshop._entry import entry_script
    from livery.workshop._env_tasks import runner_placements

    script = entry_script(tmp_path)
    assert "_ci_sync_args+=(--before-venv)" in script
    assert "WORKSHOP_DEFERRED_SYNC=1" in script
    assert '_ci_sync_args+=(--tools="$WORKSHOP_SYNC_TOOLS")' in script
    assert '_run sync --locked "${_ci_sync_args[@]}" >&2' in script

    env = {
        "RUNNER_TEMP": str(tmp_path),
        "WORKSHOP_SKIP_NATIVE_SYNC": "1",
        "WORKSHOP_SKIP_TOOLS": "1",
        "WORKSHOP_SYNC_TOOLS": "node",
        "WORKSHOP_DEFERRED_SYNC": "1",
    }
    placed = runner_placements(env)
    assert placed["WORKSHOP_SKIP_NATIVE_SYNC"] == "1"
    assert placed["WORKSHOP_SKIP_TOOLS"] == "1"
    assert placed["WORKSHOP_SYNC_TOOLS"] == "node"
    assert placed["WORKSHOP_DEFERRED_SYNC"] == "1"


def test_reconcile_tools_current_honours_skip_tools_and_subset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tools_current honours WORKSHOP_SKIP_TOOLS=1 and WORKSHOP_SYNC_TOOLS."""
    from livery.toolroom import Env, Lock, Locked
    from livery.workshop import _reconcile

    root = tmp_path / "ws"
    root.mkdir()
    lock = Lock(
        hosts=("linux-x64", "macos-arm64", "macos-x64", "windows-x64"),
        tools={
            "alpha": Locked("1.0.0"),
            "beta": Locked("2.0.0"),
        },
    )
    (root / "toolroom.lock").write_text(lock.to_toml(), encoding="utf-8")

    # WORKSHOP_SKIP_TOOLS=1 short-circuits without checking receipts.
    monkeypatch.setenv("WORKSHOP_SKIP_TOOLS", "1")
    monkeypatch.delenv("WORKSHOP_SYNC_TOOLS", raising=False)
    assert _reconcile.tools_current(root) == ""

    # WORKSHOP_SYNC_TOOLS narrows the required tool names passed to Env.check.
    monkeypatch.delenv("WORKSHOP_SKIP_TOOLS", raising=False)
    monkeypatch.setenv("WORKSHOP_SYNC_TOOLS", "alpha")
    seen_required: list[tuple[str, ...]] = []

    def fake_check(
        self: Env,
        _lock: Any,
        *,
        host: str = "",
        required: tuple[str, ...] = (),
    ) -> dict[str, str]:
        _ = (self, _lock, host)
        seen_required.append(tuple(required))
        return {"alpha": ""}

    monkeypatch.setattr(Env, "check", fake_check)
    assert _reconcile.tools_current(root) == ""
    assert seen_required == [("alpha",)]


def test_skip_native_sync_follows_skip_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """skip_native_sync() is True whenever skip_tools() skips external toolroom."""
    from livery.workshop import _entry

    monkeypatch.delenv("WORKSHOP_SKIP_NATIVE_SYNC", raising=False)
    monkeypatch.delenv("WORKSHOP_SKIP_TOOLS", raising=False)
    monkeypatch.delenv("WORKSHOP_SYNC_TOOLS", raising=False)
    assert _entry.skip_native_sync() is False

    monkeypatch.setenv("WORKSHOP_SKIP_TOOLS", "1")
    assert _entry.skip_native_sync() is True

    monkeypatch.delenv("WORKSHOP_SKIP_TOOLS", raising=False)
    monkeypatch.setenv("WORKSHOP_SYNC_TOOLS", "")
    assert _entry.skip_native_sync() is True

    monkeypatch.setenv("WORKSHOP_SYNC_TOOLS", "rust")
    assert _entry.skip_native_sync() is False


def test_prune_uv_cache_editables_keeps_pypi_wheels_and_avoids_ci_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prune_uv_cache_editables removes editables/builds and keeps PyPI wheels."""
    from livery.workshop import _ci_tasks
    from livery.workshop._ci_tasks import ci_cache_prepare, prune_uv_cache_editables

    cache_dir = tmp_path / "uv-cache"
    editable_pkg = cache_dir / "sdists-v9" / "editable" / "abc123"
    editable_pkg.mkdir(parents=True)
    (editable_pkg / "src.whl").write_text("editable", encoding="utf-8")
    pypi_wheel = cache_dir / "wheels-v8" / "pypi" / "pytest" / "9.0.0"
    pypi_wheel.mkdir(parents=True)
    (pypi_wheel / "wheel.whl").write_text("prebuilt", encoding="utf-8")
    build_dir = cache_dir / "builds-v0" / "tmpbuild"
    build_dir.mkdir(parents=True)
    (build_dir / "a.o").write_text("obj", encoding="utf-8")

    pruned_dirs: list[Path] = []
    editables, builds = prune_uv_cache_editables(
        cache_dir, run_prune=pruned_dirs.append
    )
    assert editables == 1
    assert builds == 1
    assert pruned_dirs == [cache_dir]
    assert not (cache_dir / "sdists-v9" / "editable").exists()
    assert not (cache_dir / "builds-v0").exists()
    assert (pypi_wheel / "wheel.whl").read_text(encoding="utf-8") == "prebuilt"

    # Verify default uv invocation never passes --ci.
    uv_calls: list[tuple[str, ...]] = []

    class _FakeUv:
        def opts(self, **_kwargs: Any) -> _FakeUv:
            return self

        def __call__(self, *args: str) -> None:
            uv_calls.append(args)

    import livery.tools as toolroom_tools

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n", encoding="utf-8"
    )
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: ws)
    monkeypatch.delenv("CARGO_HOME", raising=False)
    monkeypatch.setattr(toolroom_tools, "uv", _FakeUv())
    (cache_dir / "sdists-v9" / "editable" / "def456").mkdir(parents=True)
    monkeypatch.setenv("UV_CACHE_DIR", str(cache_dir))
    ci_cache_prepare(sweep_tools=False)
    assert uv_calls == [("cache", "prune")]
    assert "--ci" not in uv_calls[0]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX setup.sh smoke test")
def test_setup_sh_forwards_before_venv_and_tools_in_github_mode(
    tmp_path: Path,
) -> None:
    """setup.sh github passes --before-venv and --tools to fm sync --locked."""
    import shutil
    import stat

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash on PATH")

    from livery.workshop._entry import entry_script

    root = tmp_path / "ws"
    root.mkdir()
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (root / "setup.sh").write_text(entry_script(root), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        "#!/bin/sh\n"
        f'echo "$@ | DEFERRED=${{WORKSHOP_DEFERRED_SYNC-unset}}" >> "{calls}"\n'
        f'mkdir -p "{root}/.venv"\nexit 0\n',
        encoding="utf-8",
    )
    uv_stub.chmod(uv_stub.stat().st_mode | stat.S_IXUSR)
    temp_dir = tmp_path / "runner-temp"
    temp_dir.mkdir()
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "RUNNER_TEMP": str(temp_dir),
        "WORKSHOP_SYNC_TOOLS": "node",
    }
    res = subprocess.run(
        [bash, "setup.sh", "github"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    lines = calls.read_text(encoding="utf-8").splitlines()
    sync_lines = [line for line in lines if "sync --locked" in line]
    assert len(sync_lines) == 1
    assert "--before-venv" in sync_lines[0]
    assert "--tools=node" in sync_lines[0]
    assert "DEFERRED=1" in sync_lines[0]


def test_static_tool_subset_includes_docs_tool_dependency_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """static_tool_subset adds dependency-closure tools for tool-backed docs steps."""
    from types import SimpleNamespace

    from livery.workshop import (
        _ci_generate,
        _composition,
        _extensions,
        _graph,
        _packages,
        _tools,
    )
    from livery.workshop._packages import Package

    root = tmp_path / "ws"
    (root / "packages" / "core_rs").mkdir(parents=True)
    (root / "packages" / "cpp_codec").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["docs", "rust", "conan"]\n',
        encoding="utf-8",
    )

    core_rs = Package(
        name="core-rs",
        path="packages/core_rs",
        directory=root / "packages" / "core_rs",
        depends=(),
        extensions=("rust", "conan"),
    )
    cpp_codec = Package(
        name="cpp-codec",
        path="packages/cpp_codec",
        directory=root / "packages" / "cpp_codec",
        depends=(),
        extensions=("cpp", "cmake", "conan"),
    )

    def _decl(ext: str) -> Any:
        if ext == "rust":
            return SimpleNamespace(
                tags=("rust",),
                tools=("rust",),
                phases={},
                phase_specs={},
                targets={
                    "docs": SimpleNamespace(
                        steps=(
                            SimpleNamespace(tools=("rust",), platform_independent=True),
                        )
                    ),
                    "conan": SimpleNamespace(steps=()),
                },
                target_tools={"conan": ("pkgconf",)},
            )
        if ext == "cmake":
            return SimpleNamespace(
                tags=("cmake",),
                tools=("cmake", "ninja"),
                phases={},
                phase_specs={},
                targets={},
                target_tools={},
            )
        if ext == "conan":
            return SimpleNamespace(
                tags=("conan",),
                tools=("conan",),
                phases={},
                phase_specs={},
                targets={},
                target_tools={},
            )
        return SimpleNamespace(
            tags=(),
            tools=(),
            phases={},
            phase_specs={},
            targets={},
            target_tools={},
        )

    monkeypatch.setattr(_extensions, "installed_declaration", _decl)
    monkeypatch.setattr(
        _extensions, "installed_set", lambda _r: ("docs", "rust", "conan")
    )
    monkeypatch.setattr(
        _extensions,
        "contributing",
        lambda _r: {"rust": ("conan", "docs")},
    )
    monkeypatch.setattr(
        _extensions, "composes_per_package", lambda name: name == "conan"
    )
    monkeypatch.setattr(_packages, "discover_packages", lambda _r: (core_rs, cpp_codec))
    monkeypatch.setattr(_composition, "extension_set", lambda pkg: pkg.extensions)
    monkeypatch.setattr(
        _graph,
        "dependencies_closure",
        lambda pkgs, _seeds: tuple(pkgs),
    )
    monkeypatch.setattr(_tools, "current_lock", lambda _r: None)

    mode, tools, _digest = _ci_generate.static_tool_subset(root)
    assert mode == "subset"
    assert {"cmake", "conan", "ninja", "pkgconf", "rust"} <= set(tools)


def test_leg_tool_subset_expands_dependency_closure_for_build_tools_and_native_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """leg_tool_subset pulls upstream build/sync tools and native sync."""
    from types import SimpleNamespace

    from livery.workshop import (
        _ci_generate,
        _composition,
        _entry,
        _extensions,
        _packages,
        _phases,
        _tools,
    )
    from livery.workshop._packages import Edge, Package

    root = tmp_path / "ws"
    for name in ("core_rs", "cpp_codec", "py_app", "py_rs"):
        (root / "packages" / name).mkdir(parents=True)
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        'extensions = ["rust", "conan", "clang-tidy", "python", "maturin"]\n',
        encoding="utf-8",
    )
    (root / "packages" / "cpp_codec" / "workshop.toml").write_text(
        '[toolroom]\nrequires = ["dep_only_extra"]\n', encoding="utf-8"
    )

    cpp_codec = Package(
        name="cpp-codec",
        path="packages/cpp_codec",
        directory=root / "packages" / "cpp_codec",
        depends=(),
        extensions=("cmake", "conan"),
    )
    core_rs = Package(
        name="core-rs",
        path="packages/core_rs",
        directory=root / "packages" / "core_rs",
        depends=(Edge(path="packages/cpp_codec", kind="runtime", floor="0.1.0"),),
        extensions=("conan", "rust"),
    )
    py_rs = Package(
        name="py-rs",
        path="packages/py_rs",
        directory=root / "packages" / "py_rs",
        depends=(),
        extensions=("maturin",),
    )
    py_app = Package(
        name="py-app",
        path="packages/py_app",
        directory=root / "packages" / "py_app",
        depends=(Edge(path="packages/py_rs", kind="runtime", floor="0.1.0"),),
        extensions=("python",),
    )

    def _step(phase: str, tool: str, *, exts: tuple[str, ...] = ()) -> Any:
        return SimpleNamespace(
            name=f"{phase}.{tool}",
            phase=phase,
            step=tool,
            enabled=True,
            isolated=False,
            platform_independent=False,
            extensions=exts,
            tools=(tool,),
        )

    def _decl(ext: str) -> Any:
        if ext == "rust":
            return SimpleNamespace(
                tools=("rust",),
                target_tools={"conan": ("pkgconf",)},
                phases={},
                phase_specs={},
                targets={},
            )
        if ext == "cmake":
            return SimpleNamespace(
                tools=("cmake", "ninja"),
                target_tools={},
                phases={
                    "build": (_step("build", "cmake_build_helper"),),
                    "test": (_step("test", "ctest_only_helper"),),
                },
                phase_specs={},
                targets={},
            )
        if ext == "conan":
            return SimpleNamespace(
                tools=("conan",),
                target_tools={},
                phases={},
                phase_specs={},
                targets={},
            )
        if ext == "clang-tidy":
            return SimpleNamespace(
                tools=("clang_tidy",),
                target_tools={},
                phases={"lint": (_step("lint", "clang_tidy", exts=("cmake",)),)},
                phase_specs={},
                targets={},
            )
        if ext == "maturin":
            return SimpleNamespace(
                tools=("rust",),
                target_tools={},
                phases={},
                phase_specs={},
                targets={},
            )
        return SimpleNamespace(
            tools=(),
            target_tools={},
            phases={},
            phase_specs={},
            targets={},
        )

    monkeypatch.setattr(_extensions, "installed_declaration", _decl)
    monkeypatch.setattr(
        _extensions,
        "installed_set",
        lambda _r: ("rust", "conan", "clang-tidy", "python", "maturin"),
    )
    monkeypatch.setattr(_extensions, "dormancy", lambda _r: ())
    monkeypatch.setattr(_extensions, "enabled_steps", lambda _r: frozenset())
    monkeypatch.setattr(
        _extensions,
        "contributing",
        lambda _r: {"rust": ("conan",)},
    )
    monkeypatch.setattr(
        _extensions, "composes_per_package", lambda name: name == "conan"
    )
    monkeypatch.setattr(
        _packages,
        "discover_packages",
        lambda _r: (cpp_codec, core_rs, py_rs, py_app),
    )
    monkeypatch.setattr(_packages, "workspace_suite", lambda _r: None)
    monkeypatch.setattr(_composition, "extension_set", lambda pkg: pkg.extensions)
    monkeypatch.setattr(
        _entry, "native_member_paths", lambda _r: frozenset({"packages/py_rs"})
    )
    monkeypatch.setattr(
        _phases,
        "declared_phases",
        lambda _scope: {
            "build": SimpleNamespace(gated=True),
            "test": SimpleNamespace(gated=True),
            "lint": SimpleNamespace(gated=True),
        },
    )
    monkeypatch.setattr(_tools, "current_lock", lambda _r: None)

    rs_tools, rs_skip_native = _ci_generate.leg_tool_subset(root, ("packages/core_rs",))
    assert rs_skip_native is True
    assert {
        "cmake",
        "cmake_build_helper",
        "conan",
        "ninja",
        "pkgconf",
        "rust",
    } <= set(rs_tools)
    assert "clang_tidy" not in rs_tools
    assert "ctest_only_helper" not in rs_tools
    assert "dep_only_extra" not in rs_tools

    app_tools, app_skip_native = _ci_generate.leg_tool_subset(
        root, ("packages/py_app",)
    )
    assert app_skip_native is False
    assert "rust" in app_tools
