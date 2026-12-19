"""Regression tests for Phase P5 generic CI caching and sync deferral."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from workshop_installed import skip_unless_installed

REPO_ROOT = Path(__file__).resolve().parents[3]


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
    from livery.toolroom.env import Lock, Locked, Toolenv
    from livery.workshop import _reconcile

    root = tmp_path / "ws"
    root.mkdir()
    lock = Lock(
        hosts=("linux-x64", "macos-arm", "macos-x64", "windows-x64"),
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

    # WORKSHOP_SYNC_TOOLS narrows the required tool names passed to Toolenv.check.
    monkeypatch.delenv("WORKSHOP_SKIP_TOOLS", raising=False)
    monkeypatch.setenv("WORKSHOP_SYNC_TOOLS", "alpha")
    seen_required: list[tuple[str, ...]] = []

    def fake_check(
        self: Toolenv,
        _lock: Any,
        *,
        host: str = "",
        required: tuple[str, ...] = (),
    ) -> dict[str, str]:
        _ = (self, _lock, host)
        seen_required.append(tuple(required))
        return {"alpha": ""}

    monkeypatch.setattr(Toolenv, "check", fake_check)
    assert _reconcile.tools_current(root) == ""
    assert seen_required == [("alpha",)]


def test_prune_uv_cache_editables_keeps_pypi_wheels_and_avoids_ci_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prune_uv_cache_editables removes editables/builds and keeps PyPI wheels."""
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

    import livery.toolroom.tools as toolroom_tools

    monkeypatch.setattr(toolroom_tools, "uv", _FakeUv())
    (cache_dir / "sdists-v9" / "editable" / "def456").mkdir(parents=True)
    monkeypatch.setenv("UV_CACHE_DIR", str(cache_dir))
    ci_cache_prepare(sweep_tools=False)
    assert uv_calls == [("cache", "prune")]
    assert "--ci" not in uv_calls[0]


def test_repo_ci_yml_satisfies_phase_p5_contracts_and_subset_hash_invariance(
    tmp_path: Path,
) -> None:
    """Generated repository ci.yml meets every Phase P5 caching contract."""
    skip_unless_installed("docs", "astro", "workflow", "coverage")
    from livery.toolroom.env import CACHE_DIRS, Lock
    from livery.workshop._ci_generate import _subset_lock_hash, generate
    from livery.workshop._extensions import declaration, register_jobs
    from workshop_docs_declared import jobs_restored

    with jobs_restored():
        for ext_name in ("docs", "workflow", "coverage"):
            decl = declaration(ext_name)
            if decl is not None and decl.additions.jobs:
                register_jobs(ext_name, decl.additions.jobs)
        ci_text = generate(REPO_ROOT)[".github/workflows/ci.yml"]
    doc = yaml.safe_load(ci_text)

    # 1. PR concurrency cancellation without cancelling pushes to main or queue.
    assert doc["concurrency"] == {
        "group": (
            "${{ github.workflow }}-"
            "${{ github.event.pull_request.number || github.run_id }}"
        ),
        "cancel-in-progress": True,
    }

    # 2. Zero raw actions/cache@; PR/queue jobs never run actions/cache/save.
    assert "uses: actions/cache@" not in ci_text
    assert "${{ runner.temp }}/footman/toolroom/tools" not in ci_text
    for job_name, job in doc["jobs"].items():
        for step in job["steps"]:
            uses = str(step.get("uses", ""))
            if uses.startswith("actions/cache/save@"):
                if job_name == "warm-cache":
                    assert job["if"] == (
                        "github.event_name == 'push' && github.ref == 'refs/heads/main'"
                        " && !contains(needs.legs.outputs.skip_merge, ',warm-cache,')"
                    )
                else:
                    assert step["if"].startswith(
                        "github.event_name == 'push' && github.ref == 'refs/heads/main'"
                    )

    # 3. warm-cache warms all [ci] runners on push to main only (gated by skip_merge).
    warm = doc["jobs"]["warm-cache"]
    assert warm["needs"] == ["legs"]
    assert warm["if"] == (
        "github.event_name == 'push' && github.ref == 'refs/heads/main'"
        " && !contains(needs.legs.outputs.skip_merge, ',warm-cache,')"
    )
    assert warm["strategy"]["matrix"]["os"] == [
        "ubuntu-latest",
        "macos-latest",
        "windows-latest",
    ]
    assert any(s.get("run") == "fm ci.cache.prepare" for s in warm["steps"])

    # 4. docs cache key has no github.sha and skips toolroom cache when all
    #    docs tools are env-mode (supplied by .venv).
    docs_steps = doc["jobs"]["docs"]["steps"]
    zensical_restore = next(
        s
        for s in docs_steps
        if str(s.get("uses", "")).startswith("actions/cache/restore@")
        and s.get("with", {}).get("path") == ".workshop/.cache/zensical"
    )
    assert "github.sha" not in zensical_restore["with"]["key"]
    assert (
        zensical_restore["with"]["key"]
        == "docs-${{ runner.os }}-${{ runner.arch }}-${{ hashFiles('uv.lock') }}"
    )
    assert not any(
        "footman/toolroom" in str(s.get("with", {}).get("path", "")) for s in docs_steps
    )
    docs_enter = next(s for s in docs_steps if s.get("name") == "Enter the workspace")
    assert docs_enter["env"]["WORKSHOP_SKIP_TOOLS"] == "1"

    # 5. Control-plane jobs omit toolroom cache and set WORKSHOP_SKIP_TOOLS=1.
    for cp in ("legs", "gate", "release-dispatch"):
        cp_steps = doc["jobs"][cp]["steps"]
        assert not any(
            "footman/toolroom" in str(s.get("with", {}).get("path", ""))
            for s in cp_steps
        )
        enter = next(s for s in cp_steps if s.get("name") == "Enter the workspace")
        assert enter["env"]["WORKSHOP_SKIP_TOOLS"] == "1"
    assert not any(
        "actions/cache" in str(s.get("uses", ""))
        for s in doc["jobs"]["govern"]["steps"]
    )

    # 6. Synthesized build-* site jobs use subset tool cache for node alone.
    expected_store_paths = [
        f"${{{{ runner.temp }}}}/footman/toolroom/{name}" for name in CACHE_DIRS
    ]
    for build_job in ("build-extensions-site", "build-tools-site", "build-website"):
        steps = doc["jobs"][build_job]["steps"]
        enter = next(s for s in steps if s.get("name") == "Enter the workspace")
        assert enter["env"]["WORKSHOP_SYNC_TOOLS"] == "node"
        assert enter["env"]["WORKSHOP_SKIP_NATIVE_SYNC"] == "1"
        tool_step = next(
            s
            for s in steps
            if str(s.get("uses", "")).startswith("actions/cache/restore@")
            and "footman/toolroom" in str(s.get("with", {}).get("path", ""))
        )
        assert tool_step["with"]["path"].strip().splitlines() == expected_store_paths
        assert tool_step["with"]["key"].startswith(
            "tools-v2-sub-node-${{ runner.os }}-${{ runner.arch }}-"
        )

    # 7. Subset hash is invariant to unrelated toolroom.lock entries.
    lock = Lock.load(REPO_ROOT / "toolroom.lock")
    base_node_hash = _subset_lock_hash(lock, ("node",))
    mutated_tools = dict(lock.tools)
    from dataclasses import replace

    mutated_tools["ruff"] = replace(mutated_tools["ruff"], version="99.99.99")
    mutated_lock = Lock(hosts=lock.hosts, tools=mutated_tools)
    assert _subset_lock_hash(mutated_lock, ("node",)) == base_node_hash
    mutated_tools["node"] = replace(mutated_tools["node"], version="99.99.99")
    changed_lock = Lock(hosts=lock.hosts, tools=mutated_tools)
    assert _subset_lock_hash(changed_lock, ("node",)) != base_node_hash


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
