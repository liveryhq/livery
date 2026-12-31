"""Phase 1 narrowing, root attribution, uv.lock, module reach, and pages tests."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from livery import git
from livery.workshop import (
    _ci_generate,
    _declaration,
    _extensions,
    _footprint,
    _graph,
    _plan,
    _proved,
    _steps,
)
from livery.workshop._ci_context import RunContext
from livery.workshop._packages import discover_packages
from livery.workshop._phases import PhaseContext
from workshop_installed import skip_unless_installed

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _write_py_pkg(
    root: Path,
    rel: str,
    name: str,
    *,
    depends: tuple[str, ...] = (),
    selection: str = "on",
) -> Path:
    pkg = root / rel
    mod_name = name.replace("-", "_")
    (pkg / "src" / mod_name).mkdir(parents=True, exist_ok=True)
    (pkg / "tests").mkdir(parents=True, exist_ok=True)
    (pkg / "src" / mod_name / "__init__.py").write_text(
        '"""Public API."""\n\nfrom ._tools import helper\n\n__all__ = ["helper"]\n',
        encoding="utf-8",
    )
    (pkg / "src" / mod_name / "_tools.py").write_text(
        "def helper(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (pkg / "tests" / f"test_{mod_name}.py").write_text(
        "def test_ok() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    dep_toml = "".join(
        f'\n[[depends]]\npath = "{dep}"\nkind = "runtime"\nfloor = "0.1.0"\n'
        for dep in depends
    )
    (pkg / "workshop.toml").write_text(
        f'name = "acme-{name}"\n{dep_toml}\n[tests]\nselection = "{selection}"\n',
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        f'[project]\nname = "acme-{name}"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    return pkg


def _write_rust_pkg(root: Path, rel: str, name: str) -> Path:
    pkg = root / rel
    (pkg / "src").mkdir(parents=True, exist_ok=True)
    (pkg / "src" / "lib.rs").write_text(
        "pub fn add(a: i32, b: i32) -> i32 { a + b }\n",
        encoding="utf-8",
    )
    (pkg / "Cargo.toml").write_text(
        f'[package]\nname = "acme-{name}"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (pkg / "workshop.toml").write_text(
        f'name = "acme-{name}"\n',
        encoding="utf-8",
    )
    return pkg


def test_ruff_toml_and_toolroom_lock_narrow_to_owning_steps_and_zero_windows_legs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing ruff.toml or one toolroom.lock pin wakes only matching steps."""
    skip_unless_installed("python", "pytest", "ruff", "rust", "nextest", "kani")
    from livery.footman import _registry as footman_registry

    state = _steps.snapshot()
    try:
        ws_dir = tmp_path / "ws"
        origin_dir = tmp_path / "origin.git"
        ws_dir.mkdir()
        _git(tmp_path, "init", "--bare", "-q", str(origin_dir))
        tmp_path = ws_dir

        (tmp_path / "workshop.toml").write_text(
            "[workspace]\n"
            'name = "acme"\n'
            'extensions = ["kani", "nextest", "pytest", "python", "ruff", "rust"]\n\n'
            "[forge]\n"
            'kind = "github"\n'
            'owner = "acme"\n\n'
            "[ci]\n"
            "affected-legs = true\n"
            'runners = ["ubuntu-latest", "windows-latest"]\n'
            'python-versions = ["3.14"]\n',
            encoding="utf-8",
        )
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "acme"\nrequires-python = ">=3.14"\n',
            encoding="utf-8",
        )
        (tmp_path / "Cargo.toml").write_text(
            '[workspace]\nmembers = ["packages/rust/cbor"]\nresolver = "2"\n',
            encoding="utf-8",
        )
        (tmp_path / "ruff.toml").write_text("line-length = 88\n", encoding="utf-8")
        (tmp_path / "toolroom.lock").write_text(
            "schema = 1\nhosts = []\n\n"
            '[tools.ruff]\nversion = "0.15.0"\n\n'
            '[tools.cargo-nextest]\nversion = "0.9.90"\n\n'
            '[tools.kani]\nversion = "0.66.0"\n',
            encoding="utf-8",
        )
        _write_py_pkg(tmp_path, "packages/strongroom", "strongroom")
        _write_rust_pkg(tmp_path, "packages/rust/cbor", "cbor")
        _git(tmp_path, "init", "-q", "-b", "main")
        _git(tmp_path, "remote", "add", "origin", str(origin_dir))
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-q", "-m", "init")
        _git(tmp_path, "push", "-q", "-u", "origin", "main")
        base_sha = _git(tmp_path, "rev-parse", "HEAD")

        monkeypatch.setattr(_extensions, "workspace_root", lambda start=None: tmp_path)
        with footman_registry.capture():
            _extensions.mount_extensions(tmp_path)

        pkgs = discover_packages(tmp_path)
        graph = _graph.build_repository_graph(tmp_path, pkgs)

        # 1. Edit ruff.toml: 0 affected packages, only lint.ruff & format.ruff run,
        # run_test is False (0 Windows legs, 0 pytest/nextest/kani units).
        (tmp_path / "ruff.toml").write_text("line-length = 100\n", encoding="utf-8")
        scope_ruff = _graph.affected_from_paths(
            tmp_path, pkgs, ("ruff.toml",), before=base_sha
        )
        assert scope_ruff is not None
        assert scope_ruff.packages == ()
        assert scope_ruff.widen_extensions == frozenset({"ruff"})

        pr_run = RunContext(
            forge="github",
            run_id="9001",
            event="pull_request",
            ref="refs/pull/1/merge",
            base_ref="main",
            head_sha=base_sha,
        )
        plan_ruff = _plan.plan_run(
            graph,
            "tree-ruff",
            None,
            _plan.RunPolicy(
                use_proved=False,
                use_diff_narrowing=True,
                changed_paths=("ruff.toml",),
                before_ref=base_sha,
            ),
            root=tmp_path,
            run=pr_run,
        )
        assert plan_ruff.run_static is True
        assert plan_ruff.run_test is False
        assert plan_ruff.legs == {}
        static_ctx = PhaseContext(root=tmp_path, packages=pkgs, trigger="pull-request")
        from livery.workshop._quality import _candidate_units

        all_static_units = {
            _proved.unit_id(rec.name, tgt)
            for rec, tgt in _candidate_units(static_ctx, role="static")
        }
        scheduled_static = all_static_units - set(plan_ruff.static_skip_units)
        assert scheduled_static
        assert scheduled_static == {
            "drift.check@.",
            "format.ruff@packages/strongroom",
            "lint.ruff@packages/strongroom",
            "security.check@.",
        }
        assert not any(
            uid.startswith(("test.pytest", "test.nextest", "lint.kani"))
            for uid in scheduled_static
        )

        # 2. Revert ruff.toml and bump [tools.ruff] in toolroom.lock: wakes ruff only.
        (tmp_path / "ruff.toml").write_text("line-length = 88\n", encoding="utf-8")
        (tmp_path / "toolroom.lock").write_text(
            "schema = 1\nhosts = []\n\n"
            '[tools.ruff]\nversion = "0.15.1"\n\n'
            '[tools.cargo-nextest]\nversion = "0.9.90"\n\n'
            '[tools.kani]\nversion = "0.66.0"\n',
            encoding="utf-8",
        )
        scope_tlock = _graph.affected_from_paths(
            tmp_path, pkgs, ("toolroom.lock",), before=base_sha
        )
        assert scope_tlock is not None
        assert scope_tlock.packages == ()
        assert scope_tlock.widen_tools == frozenset({"ruff"})
        for step_name, expected in (
            ("lint.ruff", True),
            ("format.ruff", True),
            ("test.pytest", False),
            ("test.nextest", False),
            ("lint.kani", False),
        ):
            rec = _steps.step_for(step_name)
            assert _graph.step_widened_by_scope(tmp_path, rec, scope_tlock) is expected
    finally:
        _steps.restore(state)


def test_cross_os_uv_lock_markers_and_private_interface_fallback_and_dir_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uv.lock markers match Windows colorama; private edits preserve fallback fp."""
    skip_unless_installed("python")
    from livery.footman import _registry as footman_registry

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python"]\n',
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "acme"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        'version = 1\nrequires-python = ">=3.14"\n\n'
        "[[package]]\n"
        'name = "acme"\n'
        'version = "0.1.0"\n'
        'source = { virtual = "." }\n'
        'dependencies = [{ name = "pytest" }]\n\n'
        "[[package]]\n"
        'name = "pytest"\n'
        'version = "9.1.1"\n'
        "dependencies = [\n"
        '    { name = "colorama", marker = "sys_platform == \'win32\'" },\n'
        '    { name = "pluggy" },\n'
        '    { name = "tomli", marker = "python_full_version < \'3.11\'" },\n'
        "]\n\n"
        "[[package]]\n"
        'name = "colorama"\n'
        'version = "0.4.6"\n\n'
        "[[package]]\n"
        'name = "pluggy"\n'
        'version = "1.5.0"\n\n'
        "[[package]]\n"
        'name = "tomli"\n'
        'version = "2.0.1"\n',
        encoding="utf-8",
    )
    base_pkg = _write_py_pkg(tmp_path, "packages/base", "base")
    _write_py_pkg(tmp_path, "packages/consumer", "consumer", depends=("packages/base",))
    (tmp_path / ".gitignore").write_text("/.custom-root-cache/\n", encoding="utf-8")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")

    state = _steps.snapshot()
    try:
        monkeypatch.setattr(_extensions, "workspace_root", lambda start=None: tmp_path)
        with footman_registry.capture():
            _extensions.mount_extensions(tmp_path)

        # 1. Cross-OS uv.lock derivation agrees with Windows colorama marker.
        win_dists = _proved.uv_lock_distributions_for_platform(
            tmp_path, _proved.Platform(os="windows-latest", image="", python="3.14")
        )
        lin_dists = _proved.uv_lock_distributions_for_platform(
            tmp_path, _proved.Platform(os="ubuntu-latest", image="", python="3.14")
        )
        mac_dists = _proved.uv_lock_distributions_for_platform(
            tmp_path, _proved.Platform(os="macos-latest", image="", python="3.14")
        )
        assert win_dists is not None and lin_dists is not None and mac_dists is not None
        assert win_dists.get("colorama") == "0.4.6"
        assert "colorama" not in lin_dists
        assert "colorama" not in mac_dists
        assert "tomli" not in win_dists and "tomli" not in lin_dists
        assert win_dists["pluggy"] == lin_dists["pluggy"] == "1.5.0"

        # 2. Private edit in base/_tools.py keeps consumer's fallback fingerprint.
        pkgs = discover_packages(tmp_path)
        consumer_item = "packages/consumer/tests/test_consumer.py"
        fp0 = _proved.unrecorded_fallback_fingerprint(
            tmp_path, consumer_item, mode="closure", packages=pkgs
        )
        (base_pkg / "src" / "base" / "_tools.py").write_text(
            "def _secret_internal() -> int:\n    return 99\n\n"
            "def helper(x: int) -> int:\n    return x + _secret_internal()\n",
            encoding="utf-8",
        )
        fp1 = _proved.unrecorded_fallback_fingerprint(
            tmp_path, consumer_item, mode="closure", packages=pkgs
        )
        assert fp1 == fp0

        # Changing public signature of helper DOES move consumer's fallback fingerprint.
        (base_pkg / "src" / "base" / "_tools.py").write_text(
            "def helper(x: int, scale: int = 1) -> int:\n    return x * scale\n",
            encoding="utf-8",
        )
        fp2 = _proved.unrecorded_fallback_fingerprint(
            tmp_path, consumer_item, mode="closure", packages=pkgs
        )
        assert fp2 != fp0

        # 3. dir_listing_digest(root, ".") ignores untracked <root>/target/ and /<dir>/.
        d0 = _footprint.dir_listing_digest(tmp_path, ".")
        sub_d0 = _footprint.dir_listing_digest(tmp_path, "packages/base")
        (tmp_path / "target" / "debug").mkdir(parents=True)
        (tmp_path / ".custom-root-cache").mkdir()
        assert _footprint.dir_listing_digest(tmp_path, ".") == d0
        # Root-anchored /.custom-root-cache/ only ignores root; target/ is global.
        (base_pkg / "target").mkdir()
        assert _footprint.dir_listing_digest(tmp_path, "packages/base") == sub_d0
        (base_pkg / ".custom-root-cache").mkdir()
        assert _footprint.dir_listing_digest(tmp_path, "packages/base") != sub_d0
    finally:
        _steps.restore(state)


def test_module_reach_provider_digest_and_pr_queue_leg_plan_intersection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreachable provider edits keep lint.kani stable; PR/queue legs intersect."""
    skip_unless_installed("python", "pytest", "rust", "nextest", "kani")
    from livery.footman import _registry as footman_registry

    state = _steps.snapshot()
    try:
        ws_dir = tmp_path / "ws"
        origin_dir = tmp_path / "origin.git"
        ws_dir.mkdir()
        _git(tmp_path, "init", "--bare", "-q", str(origin_dir))
        tmp_path = ws_dir

        (tmp_path / "workshop.toml").write_text(
            "[workspace]\n"
            'name = "acme"\n'
            'extensions = ["kani", "nextest", "pytest", "python", "rust"]\n\n'
            "[forge]\n"
            'kind = "github"\n'
            'owner = "acme"\n\n'
            "[ci]\n"
            "affected-legs = true\n"
            'runners = ["ubuntu-latest", "windows-latest"]\n'
            'python-versions = ["3.14"]\n',
            encoding="utf-8",
        )
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "acme"\nrequires-python = ">=3.14"\n',
            encoding="utf-8",
        )
        (tmp_path / "Cargo.toml").write_text(
            "[workspace]\n"
            'members = ["packages/rust/cbor", "packages/rust/os"]\n'
            'resolver = "2"\n',
            encoding="utf-8",
        )

        # Build provider packages with lazy _EXPORTS in strongroom and toolroom.
        sr = tmp_path / "packages" / "strongroom" / "src" / "acme" / "strongroom"
        sr.mkdir(parents=True)
        (sr / "__init__.py").write_text(
            "_EXPORTS: dict[str, str] = {\n"
            '    "Store": "acme.strongroom._store",\n'
            '    "gc": "acme.strongroom._gc",\n'
            "}\n",
            encoding="utf-8",
        )
        (sr / "_store.py").write_text("STORE = 1\n", encoding="utf-8")
        (sr / "_gc.py").write_text("GC = 1\n", encoding="utf-8")
        (tmp_path / "packages" / "strongroom" / "tests").mkdir()
        (tmp_path / "packages" / "strongroom" / "tests" / "test_sr.py").write_text(
            "def test_sr() -> None:\n    assert True\n", encoding="utf-8"
        )
        (tmp_path / "packages" / "strongroom" / "workshop.toml").write_text(
            'name = "acme-strongroom"\n[tests]\nselection = "on"\n', encoding="utf-8"
        )
        (tmp_path / "packages" / "strongroom" / "pyproject.toml").write_text(
            '[project]\nname = "acme-strongroom"\nversion = "0.1.0"\n', encoding="utf-8"
        )

        tr = tmp_path / "packages" / "toolroom" / "src" / "acme" / "toolroom"
        tr.mkdir(parents=True)
        (tr / "__init__.py").write_text(
            "_EXPORTS: dict[str, str] = {\n"
            '    "Env": "acme.toolroom._env",\n'
            '    "doctor": "acme.toolroom._doctor",\n'
            "}\n",
            encoding="utf-8",
        )
        (tr / "_env.py").write_text(
            "from acme.strongroom import Store\nENV = 1\n", encoding="utf-8"
        )
        (tr / "_doctor.py").write_text("DOCTOR = 1\n", encoding="utf-8")
        (tmp_path / "packages" / "toolroom" / "workshop.toml").write_text(
            'name = "acme-toolroom"\n'
            "[[depends]]\n"
            'path = "packages/strongroom"\n'
            'kind = "runtime"\n'
            'floor = "0.1.0"\n',
            encoding="utf-8",
        )
        (tmp_path / "packages" / "toolroom" / "pyproject.toml").write_text(
            '[project]\nname = "acme-toolroom"\nversion = "0.1.0"\n', encoding="utf-8"
        )

        ek = tmp_path / "packages" / "ext-kani" / "src" / "acme" / "ext_kani"
        ek.mkdir(parents=True)
        (ek / "__init__.py").write_text("", encoding="utf-8")
        (ek / "extension.toml").write_text(
            '[extension]\ndescription = "kani"\napi-version = 1\n', encoding="utf-8"
        )
        (ek / "_steps.py").write_text(
            "from acme.toolroom import Env\n\n"
            "def kani_check(ctx: object) -> None:\n    pass\n",
            encoding="utf-8",
        )
        (tmp_path / "packages" / "ext-kani" / "workshop.toml").write_text(
            'name = "acme-ext-kani"\n'
            "[[depends]]\n"
            'path = "packages/toolroom"\n'
            'kind = "runtime"\n'
            'floor = "0.1.0"\n',
            encoding="utf-8",
        )
        (tmp_path / "packages" / "ext-kani" / "pyproject.toml").write_text(
            '[project]\nname = "acme-ext-kani"\nversion = "0.1.0"\n', encoding="utf-8"
        )

        _write_rust_pkg(tmp_path, "packages/rust/cbor", "cbor")
        _write_rust_pkg(tmp_path, "packages/rust/os", "os")
        _write_py_pkg(tmp_path, "packages/ci", "ci")

        _git(tmp_path, "init", "-q", "-b", "main")
        _git(tmp_path, "remote", "add", "origin", str(origin_dir))
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-q", "-m", "init")
        _git(tmp_path, "push", "-q", "-u", "origin", "main")
        base_sha = _git(tmp_path, "rev-parse", "HEAD")

        monkeypatch.setattr(_extensions, "workspace_root", lambda start=None: tmp_path)
        with footman_registry.capture():
            _extensions.mount_extensions(tmp_path)

        pkgs = discover_packages(tmp_path)
        ctx = PhaseContext(root=tmp_path, packages=pkgs)
        kani_rec = _declaration.Reference("acme.ext_kani._steps", "kani_check")
        custom_kani = _steps.StepRecord(
            step="kani-custom",
            phase="lint",
            run=kani_rec,
            extensions=("rust",),
            extension="kani",
        )
        monkeypatch.setattr(
            _proved.FingerprintContext,
            "extension_provider",
            lambda self, ext: "packages/ext-kani" if ext == "kani" else "",
        )

        fp0 = _proved.step_fingerprint(custom_kani, ctx, "packages/rust/cbor")

        # Unreachable strongroom/_gc.py and toolroom/_doctor.py keep lint.kani stable.
        (sr / "_gc.py").write_text("GC = 2\n", encoding="utf-8")
        (tr / "_doctor.py").write_text("DOCTOR = 2\n", encoding="utf-8")
        assert _proved.step_fingerprint(custom_kani, ctx, "packages/rust/cbor") == fp0

        # Editing imported strongroom/_store.py moves the key!
        (sr / "_store.py").write_text("STORE = 2\n", encoding="utf-8")
        fp1 = _proved.step_fingerprint(custom_kani, ctx, "packages/rust/cbor")
        assert fp1 != fp0

        # Editing extension.toml also moves the key!
        (ek / "extension.toml").write_text(
            '[extension]\ndescription = "kani v2"\napi-version = 1\n', encoding="utf-8"
        )
        fp2 = _proved.step_fingerprint(custom_kani, ctx, "packages/rust/cbor")
        assert fp2 != fp1

        # PR and livery-queue/* batch runs touching only packages/strongroom/src/
        # never schedule packages/rust/cbor, packages/rust/os, or packages/ci even
        # when proved store has stale rows leaving rust/cbor, rust/os, ci unproved.
        store = git.StateStore(
            tmp_path,
            in_ci=True,
            identity=("tester", "tester@example.invalid"),
            snapshot_variable="TEST_P1_SNAP",
        )
        plat_u = _proved.Platform(os="ubuntu-latest", image="", python="3.14")
        _proved.write_observations(
            tmp_path,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="packages/ci",
                    verdict=_proved.GREEN,
                    fingerprint="stale-ci-fp",
                    platform=plat_u,
                    run="1",
                    sha=base_sha,
                    branch="main",
                )
            ],
            base="main",
            leg="test-ubuntu-latest-3.14",
            store=store,
        )
        graph = _graph.build_repository_graph(tmp_path, pkgs)
        changed = ("packages/strongroom/src/acme/strongroom/_gc.py",)
        for run_ctx in (
            RunContext(
                forge="github",
                run_id="9010",
                event="pull_request",
                ref="refs/pull/9/merge",
                base_ref="main",
                head_sha=base_sha,
            ),
            RunContext(
                forge="github",
                run_id="9011",
                event="push",
                ref="refs/heads/livery-queue/main",
                head_ref="livery-queue/main",
                head_sha=base_sha,
            ),
        ):
            rp = _plan.plan_run(
                graph,
                "tree-sr",
                store,
                _plan.RunPolicy(
                    use_proved=True,
                    use_diff_narrowing=True,
                    changed_paths=changed,
                    before_ref=base_sha,
                ),
                root=tmp_path,
                run=run_ctx,
            )
            for lp in rp.legs.values():
                assert "packages/rust/cbor" not in lp.packages
                assert "packages/rust/os" not in lp.packages
                assert "packages/ci" not in lp.packages
                assert "test.nextest@packages/rust/cbor" in lp.skip_units
                assert "test.nextest@packages/rust/os" in lp.skip_units
                assert "test.pytest@packages/ci" in lp.skip_units
    finally:
        _steps.restore(state)


def test_pages_yml_excludes_tests_paths_and_fast_paths_site_cache_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pages.yml excludes **/tests/** and defers tool/native sync to cache miss."""
    skip_unless_installed("docs", "pages", "python")
    from livery.footman import _registry as footman_registry

    state = _steps.snapshot()
    try:
        ws_dir = tmp_path / "ws"
        origin_dir = tmp_path / "origin.git"
        ws_dir.mkdir()
        _git(tmp_path, "init", "--bare", "-q", str(origin_dir))
        tmp_path = ws_dir

        (tmp_path / "workshop.toml").write_text(
            "[workspace]\n"
            'name = "acme"\n'
            'extensions = ["docs", "pages", "python"]\n\n'
            "[forge]\n"
            'kind = "github"\n'
            'owner = "acme"\n\n'
            "[ci]\n"
            'runners = ["ubuntu-latest"]\n'
            'python-versions = ["3.14"]\n\n'
            "[[destinations.site]]\n"
            'name = "docs"\n'
            'provider = "pages"\n'
            'path = "site"\n'
            'build-task = "docs.build"\n',
            encoding="utf-8",
        )
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "acme"\nrequires-python = ">=3.14"\n',
            encoding="utf-8",
        )
        (tmp_path / "toolroom.lock").write_text(
            'schema = 1\nhosts = []\n\n[tools.zensical]\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        for idx in range(20):
            _write_py_pkg(tmp_path, f"packages/pkg{idx}", f"pkg{idx}")

        monkeypatch.setattr(_extensions, "workspace_root", lambda start=None: tmp_path)
        with footman_registry.capture():
            _extensions.mount_extensions(tmp_path)
            files = _ci_generate.generate(tmp_path)
        pages_doc = yaml.safe_load(files[".github/workflows/pages.yml"])
        on_section = pages_doc.get("on") or pages_doc[True]
        push_paths = on_section["push"]["paths"]
        assert "packages/**/src/**" in push_paths
        assert "packages/**/docs/**" in push_paths
        assert not any(
            p == "packages/**" or p.endswith("/tests/**") for p in push_paths
        )

        build_steps = pages_doc["jobs"]["build"]["steps"]
        enter_step = next(
            s for s in build_steps if s.get("name") == "Enter the workspace"
        )
        assert str(enter_step["env"]["WORKSHOP_SKIP_TOOLS"]) == "1"
        assert str(enter_step["env"]["WORKSHOP_SKIP_NATIVE_SYNC"]) == "1"
        sync_step = next(
            s for s in build_steps if s.get("name") == "Sync workspace tools"
        )
        assert "steps.site_cache.outputs.cache-hit != 'true'" in sync_step["if"]

        # PF5: warm _declaration.read hits stat cache with zero Path.read_text I/O.
        first_decl = _declaration.read("docs", "livery.extensions.docs")
        assert first_decl is not None
        with monkeypatch.context() as m:
            m.setattr(
                Path,
                "read_text",
                lambda *a, **kw: (_ for _ in ()).throw(
                    AssertionError("unexpected disk read")
                ),
            )
            assert _declaration.read("docs", "livery.extensions.docs") is first_decl
    finally:
        _steps.restore(state)


def test_pep508_marker_operators_and_uv_lock_edge_cases(tmp_path: Path) -> None:
    """Cover PEP 508 marker evaluation operators, platform envs, and uv.lock parsing."""
    vt = _proved._version_tuple  # pyright: ignore[reportPrivateUsage]
    em = _proved._eval_pep508_marker  # pyright: ignore[reportPrivateUsage]
    me = _proved._marker_env_for_platform  # pyright: ignore[reportPrivateUsage]

    assert vt("3.14.0.0") == (3, 14)
    assert vt("abc") is None
    assert vt("") is None

    env = {
        "sys_platform": "linux",
        "os_name": "posix",
        "python_version": "3.14",
        "python_full_version": "3.14.2",
    }
    assert em("   ", env) is True
    assert em("sys_platform ==", env) is True
    assert em("'lin' in sys_platform", env) is True
    assert em("'win' not in sys_platform", env) is True
    assert em("python_version == '3.14.0'", env) is True
    assert em("python_version != '3.13'", env) is True
    assert em("python_version < '3.15'", env) is True
    assert em("python_version <= '3.14'", env) is True
    assert em("python_version > '3.12'", env) is True
    assert em("python_version >= '3.14'", env) is True
    assert em("'3.12' < python_version < '3.16'", env) is True

    # Non-numeric version falls back to string comparisons cleanly.
    dev_env = {**env, "python_version": "dev"}
    assert em("python_version == 'dev'", dev_env) is True
    assert em("python_version != '3.14'", dev_env) is True
    assert em("python_version < 'zzz'", dev_env) is True
    assert em("python_version <= 'dev'", dev_env) is True
    assert em("python_version > 'aaa'", dev_env) is True
    assert em("python_version >= 'dev'", dev_env) is True

    # Boolean combinators and fail-open unsupported AST shapes.
    assert em("sys_platform == 'win32' or os_name == 'posix'", env) is True
    assert em("sys_platform == 'linux' and not (os_name == 'nt')", env) is True
    assert em("1 == 1", env) is True
    assert em("sys_platform is 'linux'", env) is True
    assert em("'bare_string'", env) is True

    arm_win = me(_proved.Platform(os="windows-11-arm", image="", python="3.14.2"))
    assert arm_win["platform_machine"] == "ARM64"
    assert arm_win["python_full_version"] == "3.14.2"
    arm_lin = me(_proved.Platform(os="ubuntu-24.04-arm", image="", python="3.14"))
    assert arm_lin["platform_machine"] == "aarch64"

    # uv.lock edge cases: missing, invalid TOML, empty package list, non-virtual roots,
    # optional/dev dependencies, package-level markers, and cache eviction >= 8.
    plat = _proved.Platform(os="ubuntu-latest", image="", python="3.14")
    assert _proved.uv_lock_distributions_for_platform(tmp_path, plat) is None

    lock_file = tmp_path / "uv.lock"
    lock_file.write_text("not = [valid\n", encoding="utf-8")
    assert _proved.uv_lock_distributions_for_platform(tmp_path, plat) is None

    lock_file.write_text("version = 1\npackage = []\n", encoding="utf-8")
    assert _proved.uv_lock_distributions_for_platform(tmp_path, plat) is None

    for idx in range(10):
        d = tmp_path / f"ws_{idx}"
        d.mkdir()
        (d / "uv.lock").write_text(
            "version = 1\n\n"
            "[[package]]\n"
            'name = ""\n'
            'version = "0.1.0"\n\n'
            "[[package]]\n"
            'name = "win-only"\n'
            'version = "1.0.0"\n'
            "marker = \"sys_platform == 'win32'\"\n\n"
            "[[package]]\n"
            f'name = "root-{idx}"\n'
            'version = "0.2.0"\n'
            'dependencies = [{ name = "" }, { name = "opt-dep" }]\n'
            "[package.optional-dependencies]\n"
            'extra = [{ name = "extra-pkg" }]\n'
            "[package.dev-dependencies]\n"
            'dev = [{ name = "dev-pkg" }]\n\n'
            "[[package]]\n"
            'name = "opt-dep"\n'
            'version = "1.1.0"\n\n'
            "[[package]]\n"
            'name = "extra-pkg"\n'
            'version = "2.0.0"\n\n'
            "[[package]]\n"
            'name = "dev-pkg"\n'
            'version = "3.0.0"\n',
            encoding="utf-8",
        )
        res = _proved.uv_lock_distributions_for_platform(d, plat)
        assert res is not None
        assert "win-only" not in res
        assert res[f"root-{idx}"] == "0.2.0"
        assert res["extra-pkg"] == "2.0.0"
        assert res["dev-pkg"] == "3.0.0"


def test_ast_module_reach_promotion_merge_and_ini_digest_branches(
    tmp_path: Path,
) -> None:
    """Cover AST import reach edge cases, promotion valid_rows pruning, and INI hash."""
    from datetime import UTC, datetime

    from livery.workshop._declaration import CodedFix, Reference
    from livery.workshop._influence import Inputs

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = []\n', encoding="utf-8"
    )
    # Package with top-level src/__init__.py, broken init, plain _EXPORTS = {...},
    # non-literal _EXPORTS = dict(), non-.py data file, TYPE_CHECKING + else,
    # try/except handler imports, star import, relative import, and lazy alias attrs.
    p_lazy = tmp_path / "packages" / "lazy"
    (p_lazy / "src" / "lazy_pkg" / "subpkg").mkdir(parents=True)
    (p_lazy / "src" / "__init__.py").write_text("# root src init\n", encoding="utf-8")
    (p_lazy / "src" / "lazy_pkg" / "__init__.py").write_text(
        '_EXPORTS = {" Alpha": "lazy_pkg._alpha", "Beta": "lazy_pkg._beta"}\n'
        '_EXPORTS = {"Alpha": "lazy_pkg._alpha", "Beta": "lazy_pkg._beta"}\n',
        encoding="utf-8",
    )
    (p_lazy / "src" / "lazy_pkg" / "_alpha.py").write_text("A = 1\n", encoding="utf-8")
    (p_lazy / "src" / "lazy_pkg" / "_beta.py").write_text("B = 1\n", encoding="utf-8")
    (p_lazy / "src" / "lazy_pkg" / "_plain_mod.py").write_text(
        "P = 1\n", encoding="utf-8"
    )
    (p_lazy / "src" / "lazy_pkg" / "data.txt").write_text("v1\n", encoding="utf-8")
    (p_lazy / "src" / "lazy_pkg" / "subpkg" / "__init__.py").write_text(
        "_EXPORTS = dict()\n", encoding="utf-8"
    )
    (p_lazy / "workshop.toml").write_text('name = "acme-lazy"\n', encoding="utf-8")

    p_bad = tmp_path / "packages" / "bad"
    (p_bad / "src" / "bad_pkg").mkdir(parents=True)
    (p_bad / "src" / "bad_pkg" / "__init__.py").write_text(
        "def broken(:\n", encoding="utf-8"
    )
    (p_bad / "src" / "bad_pkg" / "_broken_mod.py").write_text(
        "def broken_mod(:\n", encoding="utf-8"
    )
    (p_bad / "workshop.toml").write_text('name = "acme-bad"\n', encoding="utf-8")

    p_step = tmp_path / "packages" / "step-ext"
    (p_step / "src" / "step_ext").mkdir(parents=True)
    (p_step / "src" / "step_ext" / "__init__.py").write_text("", encoding="utf-8")
    (p_step / "src" / "step_ext" / "_helper.py").write_text("H = 1\n", encoding="utf-8")
    (p_step / "src" / "step_ext" / "_star.py").write_text(
        "from lazy_pkg import *\n", encoding="utf-8"
    )
    (p_step / "src" / "step_ext" / "_runner.py").write_text(
        "import typing\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    import lazy_pkg._beta\n"
        "else:\n"
        "    from . import _helper\n"
        "if typing.TYPE_CHECKING:\n"
        "    pass\n"
        "try:\n"
        "    import lazy_pkg as lp\n"
        "    import unknown_external.pkg\n"
        "except ImportError:\n"
        "    from . import _star\n"
        "X = lp.Alpha\n"
        "Y = lp._plain_mod\n",
        encoding="utf-8",
    )
    (p_step / "workshop.toml").write_text(
        'name = "acme-step-ext"\n'
        "[[depends]]\n"
        'path = "packages/lazy"\n'
        'kind = "runtime"\n'
        'floor = "0.1.0"\n',
        encoding="utf-8",
    )

    pkgs = discover_packages(tmp_path)
    fp_ctx = _proved.FingerprintContext.for_root(tmp_path, pkgs)
    fp_ctx._ensure_module_index()  # pyright: ignore[reportPrivateUsage]
    assert fp_ctx._direct_module_imports("no.such.mod") == ()  # pyright: ignore[reportPrivateUsage]
    assert fp_ctx._direct_module_imports("bad_pkg._broken_mod") == ()  # pyright: ignore[reportPrivateUsage]
    direct = fp_ctx._direct_module_imports("step_ext._runner")  # pyright: ignore[reportPrivateUsage]
    assert "lazy_pkg._alpha" in direct
    assert "lazy_pkg._plain_mod" in direct
    assert "step_ext._helper" in direct
    assert "step_ext._star" in direct

    # Unmatched seed_modules uses whole-provider digest; matched includes non-.py.
    whole_lazy = fp_ctx.provider_code_digest("packages/lazy")
    assert (
        fp_ctx.provider_code_digest("packages/lazy", seed_modules=("unrelated.mod",))
        == whole_lazy
    )
    narrow_lazy = fp_ctx.provider_code_digest(
        "packages/lazy", seed_modules=("lazy_pkg._alpha",)
    )
    (p_lazy / "src" / "lazy_pkg" / "data.txt").write_text("v2\n", encoding="utf-8")
    fp_ctx2 = _proved.FingerprintContext.for_root(tmp_path, pkgs)
    assert (
        fp_ctx2.provider_code_digest("packages/lazy", seed_modules=("lazy_pkg._alpha",))
        != narrow_lazy
    )

    # step_provider_reach with CodedFix, Reference fix, and Inputs.widen Reference.
    rec_coded = _steps.StepRecord(
        step="coded",
        phase="lint",
        run=Reference("step_ext._runner", "run"),
        fix=CodedFix(
            fix=Reference("step_ext._helper", "fix"),
            safe_fix=Reference("step_ext._star", "sfix"),
        ),
        inputs=Inputs(reads=(), widen=Reference("step_ext._helper", "widen")),
        extension="custom_ext",
        reads_dependencies=True,
    )
    fp_ctx2._extension_providers["custom_ext"] = "packages/step-ext"  # pyright: ignore[reportPrivateUsage]
    fp_ctx2._extension_providers["alias_ext"] = "packages/step-ext"  # pyright: ignore[reportPrivateUsage]
    dig_a, files_a = fp_ctx2.step_provider_reach(rec_coded, ("custom_ext", "alias_ext"))
    assert dig_a
    assert "packages/step-ext/src/step_ext/_runner.py" in files_a
    rec_ref_fix = _steps.StepRecord(
        step="reffix",
        phase="format",
        run=Reference("step_ext._runner", "run"),
        fix=Reference("step_ext._helper", "fix"),
        extension="custom_ext",
    )
    dig_b, _ = fp_ctx2.step_provider_reach(rec_ref_fix, ("custom_ext",))
    assert dig_b

    # _merge_parts_entries_for_promotion with stamp_since=True and valid_rows pruning.
    blobs_by_oid = {
        b"oid_keep": '{"closure": "c1", "parts": []}\n',
        b"oid_stale_c": '{"closure": "c_stale", "parts": []}\n',
        b"oid_stale_noc": '{"parts": []}\n',
        b"oid_nonjson": "not-json\n",
    }
    merged_tree, new_texts = _proved._merge_parts_entries_for_promotion(  # pyright: ignore[reportPrivateUsage]
        existing={},
        incoming={
            "keep.json": b"oid_keep",
            "stale_c.json": b"oid_stale_c",
            "stale_noc.json": b"oid_stale_noc",
            "bad.json": b"oid_nonjson",
        },
        read_text=lambda oid: blobs_by_oid[oid],
        stamp="20261231T010000Z",
        now=datetime(2026, 12, 31, 1, 0, tzinfo=UTC),
        valid_rows={"keep.json"},
        stamp_since=True,
    )
    assert "keep.json" in new_texts
    assert "\n" not in new_texts["keep.json"]
    assert "stale_c.json" not in new_texts
    assert "20261231T010000Z.c_stale.stale_c.json" in merged_tree
    assert "stale_noc.json" not in merged_tree

    # _unrecorded_ini_digest missing, valid UTF-8 INI, warm cache, and binary fallback.
    ini_fn = _proved._unrecorded_ini_digest  # pyright: ignore[reportPrivateUsage]
    assert (
        ini_fn(
            tmp_path,
            "mypy.ini",
            closure_paths=frozenset(),
            all_package_paths=frozenset(),
        )
        == "missing"
    )
    (tmp_path / "mypy.ini").write_text(
        "[mypy]\nstrict = True\n[mypy-acme.*]\ndisallow_untyped_defs = True\n",
        encoding="utf-8",
    )
    d_ini1 = ini_fn(
        tmp_path,
        "mypy.ini",
        closure_paths=frozenset({"packages/lazy"}),
        all_package_paths=frozenset({"packages/lazy", "packages/bad"}),
    )
    assert (
        ini_fn(
            tmp_path,
            "mypy.ini",
            closure_paths=frozenset({"packages/lazy"}),
            all_package_paths=frozenset({"packages/lazy", "packages/bad"}),
        )
        == d_ini1
    )
    (tmp_path / "bad.ini").write_bytes(b"\xff\xfe\x00\x81")
    assert ini_fn(
        tmp_path,
        "bad.ini",
        closure_paths=frozenset(),
        all_package_paths=frozenset(),
    )


def test_doctor_windows_volume_harness_and_testing_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover Windows volume filesystem probes, testing.harness, and testing._env."""
    import ctypes

    from livery.footman import Failed
    from livery.toolroom import Home, ToolReceipt
    from livery.workshop import _doctor
    from livery.workshop.testing import _env as testing_env
    from livery.workshop.testing import harness

    # 1. testing.harness __dir__, valid lookup, and unknown AttributeError.
    assert "LOOP" in dir(harness)
    assert harness.LOOP is not None
    with pytest.raises(AttributeError, match="no_such_harness_attr"):
        _ = harness.no_such_harness_attr  # pyright: ignore[reportAttributeAccessIssue]

    # 2. _doctor._volume_filesystem & windows_volume_findings via mocked WinDLL.
    import ntpath
    import os
    import sys

    with monkeypatch.context() as m:
        m.setattr(sys, "platform", "linux")
        assert _doctor._volume_filesystem(tmp_path) == ""  # pyright: ignore[reportPrivateUsage]
        m.setattr(sys, "platform", "win32")
        m.setattr(os, "path", ntpath)
        m.setattr(ctypes, "WinDLL", None, raising=False)
        assert _doctor._volume_filesystem(Path("D:/work")) == ""  # pyright: ignore[reportPrivateUsage]
        assert _doctor._volume_filesystem(tmp_path) == ""  # pyright: ignore[reportPrivateUsage]

        fs_by_root = {"C:\\": "NTFS", "D:\\": "ReFS", "E:\\": ""}

        class _FakeVolKernel32:
            def GetVolumeInformationW(
                self,
                root_ptr: Any,
                _n1: object,
                _n2: int,
                _n3: object,
                _n4: object,
                _n5: object,
                fs_buf: Any,
                _buf_len: int,
            ) -> int:
                val = fs_by_root.get(str(root_ptr.value), "")
                if not val:
                    return 0
                fs_buf.value = val
                return 1

        m.setattr(ctypes, "WinDLL", lambda _n, **_kw: _FakeVolKernel32(), raising=False)
        assert _doctor._volume_filesystem(Path("D:/work")) == "ReFS"  # pyright: ignore[reportPrivateUsage]
        assert _doctor._volume_filesystem(Path("C:/work")) == "NTFS"  # pyright: ignore[reportPrivateUsage]
        assert _doctor._volume_filesystem(Path("E:/work")) == ""  # pyright: ignore[reportPrivateUsage]

        findings = _doctor.windows_volume_findings(
            Path("C:/repo"),
            platform="win32",
            environ={"RUNNER_TEMP": "D:/temp"},
        )
        assert len(findings) == 2
        assert "NTFS" in findings[0].what
        assert "is ReFS" in findings[1].what
        empty_findings = _doctor.windows_volume_findings(
            Path("E:/repo"),
            platform="win32",
            environ={"RUNNER_TEMP": "E:/temp"},
        )
        assert empty_findings == []

    # 3. testing._env (_link_matching_bins, _real_store_home, materialise_test_env).
    src_bin = tmp_path / "src_bin"
    dst_bin = tmp_path / "dst_bin"
    testing_env._link_matching_bins(src_bin, dst_bin, ("ruff",))  # pyright: ignore[reportPrivateUsage]
    assert not dst_bin.exists()

    src_bin.mkdir()
    (src_bin / "ruff").write_text("#!/bin/sh\n", encoding="utf-8")
    (src_bin / "other").write_text("#!/bin/sh\n", encoding="utf-8")
    testing_env._link_matching_bins(src_bin, dst_bin, ("ruff",))  # pyright: ignore[reportPrivateUsage]
    assert (dst_bin / "ruff").exists()
    assert not (dst_bin / "other").exists()
    # Second call skips existing destination; symlink OSError falls back to copy2.
    testing_env._link_matching_bins(src_bin, dst_bin, ("ruff",))  # pyright: ignore[reportPrivateUsage]
    (src_bin / "typos").write_text("#!/bin/sh\n", encoding="utf-8")
    with monkeypatch.context() as m:
        m.setattr(
            Path,
            "symlink_to",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("no symlink")),
        )
        testing_env._link_matching_bins(src_bin, dst_bin, ("typos",))  # pyright: ignore[reportPrivateUsage]
    assert (dst_bin / "typos").is_file()

    fake_home = tmp_path / "store_root"
    tool_dir = fake_home / "tools" / "ruff" / "0.15.0"
    tool_dir.mkdir(parents=True)
    receipt = ToolReceipt(
        tool="ruff",
        version="0.15.0",
        host="macos-arm64",
        kind="download",
        mode="path",
        paths=(str(tool_dir),),
        tool_dir=str(tool_dir),
    )
    resolved_home = testing_env._real_store_home({"bad": "x", "ruff": receipt})  # pyright: ignore[reportPrivateUsage]
    assert isinstance(resolved_home, Home)

    dummy = tmp_path / "dummy_ws"
    dummy.mkdir()
    empty_src = tmp_path / "empty_src"
    empty_src.mkdir()
    with pytest.raises(Failed, match=r"missing toolroom\.lock"):
        testing_env.materialise_test_env(dummy, empty_src)


def test_graph_root_fragments_toolroom_lock_and_manifest_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover toolroom_lock_changed_tools, step_widened_by_scope, and manifests."""
    from livery.workshop._declaration import DeclaredOutput, DeclMeta

    # 1. toolroom_lock_changed_tools edge cases.
    tlc = _graph.toolroom_lock_changed_tools
    assert tlc(None, "not = [valid") is None
    assert tlc(None, "") == frozenset({"*"})
    assert tlc(None, '[tools.ruff]\nversion = "0.15.0"\n') == frozenset({"ruff"})
    assert tlc("not = [valid", '[tools.ruff]\nversion = "0.15.0"\n') is None
    assert tlc(
        'schema = 1\n[tools.ruff]\nversion = "0.15.0"\n',
        'schema = 2\n[tools.ruff]\nversion = "0.15.0"\n',
    ) == frozenset({"ruff"})
    assert tlc("schema = 1\n", "schema = 2\n") == frozenset({"*"})

    # 2. step_widened_by_scope edge cases.
    rec_with_tool = _steps.StepRecord(
        step="nextest",
        phase="test",
        run=lambda _ctx: None,
        tools=("cargo_nextest",),
        extension="nextest",
    )
    rec_no_tool = _steps.StepRecord(
        step="plain",
        phase="lint",
        run=lambda _ctx: None,
        extension="",
    )
    assert _graph.step_widened_by_scope(tmp_path, rec_with_tool, None) is True
    empty_scope = _graph.Scope((), {})
    assert _graph.step_widened_by_scope(tmp_path, rec_with_tool, empty_scope) is False
    star_scope = _graph.Scope((), {}, widen_tools=frozenset({"*"}))
    assert _graph.step_widened_by_scope(tmp_path, rec_with_tool, star_scope) is True
    assert _graph.step_widened_by_scope(tmp_path, rec_no_tool, star_scope) is False
    hyphen_scope = _graph.Scope((), {}, widen_tools=frozenset({"cargo-nextest"}))
    (tmp_path / "workshop.toml").write_text("not = [valid\n", encoding="utf-8")
    assert _graph.step_widened_by_scope(tmp_path, rec_with_tool, hyphen_scope) is True

    # 3. root_fragment_owners target_fragments and for/<target>/root content dir.
    fake_content = tmp_path / "ext_content"
    (fake_content / "for" / "python" / "root").mkdir(parents=True)
    (fake_content / "for" / "python" / "root" / ".custom-lint.toml.jinja").write_text(
        "ok = true\n", encoding="utf-8"
    )
    (fake_content / "for" / "empty_target").mkdir(parents=True)
    fake_meta = DeclMeta(
        path=tmp_path / "extension.toml",
        requires=(),
        dormant_until="",
        platform_neutral=True,
        tools=(),
        target_tools={},
        for_targets=frozenset({"python"}),
        categories=(),
        env=(),
        fragments=(DeclaredOutput(target="once.toml", once=True),),
        target_fragments={
            "python": (
                DeclaredOutput(target="once-for.toml", once=True),
                DeclaredOutput(target=".target-frag.toml"),
            )
        },
    )
    with monkeypatch.context() as m:
        m.setattr(_extensions, "installed_extensions", lambda: ("custom",))
        m.setattr(
            _extensions,
            "_installed_meta",
            lambda name: fake_meta if name == "custom" else None,
        )
        m.setattr(
            _extensions,
            "extension_content",
            lambda name: fake_content if name == "custom" else None,
        )
        owners = _graph.root_fragment_owners(None)
    assert owners[".target-frag.toml"] == frozenset({"custom", "python"})
    assert owners[".custom-lint.toml"] == frozenset({"custom", "python"})
    assert "once.toml" not in owners
    assert "once-for.toml" not in owners

    # 4. _attribute non-UTF-8 and malformed toolroom.lock + _manifest_name_at helpers.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = []\n', encoding="utf-8"
    )
    _write_py_pkg(repo, "packages/a", "a")
    (repo / "fixtures_manifests" / "js").mkdir(parents=True)
    (repo / "fixtures_manifests" / "js" / "package.json").write_text(
        '{"name": "acme-web"}\n', encoding="utf-8"
    )
    (repo / "fixtures_manifests" / "badjs").mkdir(parents=True)
    (repo / "fixtures_manifests" / "badjs" / "package.json").write_text(
        "{bad\n", encoding="utf-8"
    )
    (repo / "fixtures_manifests" / "badtoml").mkdir(parents=True)
    (repo / "fixtures_manifests" / "badtoml" / "Cargo.toml").write_text(
        "not = [valid\n", encoding="utf-8"
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    sha = _git(repo, "rev-parse", "HEAD")

    pkgs_r = discover_packages(repo)
    (repo / "toolroom.lock").write_bytes(b"\xff\xfe\x00\x81")
    assert (
        _graph.affected_from_paths(repo, pkgs_r, ("toolroom.lock",), before=sha) is None
    )
    (repo / "toolroom.lock").write_text("not = [valid\n", encoding="utf-8")
    assert (
        _graph.affected_from_paths(repo, pkgs_r, ("toolroom.lock",), before=sha) is None
    )

    mna = _graph._manifest_name_at  # pyright: ignore[reportPrivateUsage]
    assert mna(repo, sha, "packages/a", ("pyproject.toml",)) == "acme-a"
    assert mna(repo, sha, "fixtures_manifests/js", ("package.json",)) == "acme-web"
    assert mna(repo, sha, "fixtures_manifests/badjs", ("package.json",)) == ""
    assert mna(repo, sha, "fixtures_manifests/badtoml", ("Cargo.toml",)) == ""
    ivc = _graph._is_virtual_cargo_toml  # pyright: ignore[reportPrivateUsage]
    assert ivc('[workspace]\nmembers = ["a"]\n') is True
    assert ivc("not = [valid\n") is False


def test_plan_selected_items_balance_and_ci_generate_job_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _selected_items_for_leg narrowing, _step_diff_moved_globally, balance."""
    from livery.workshop import _balance
    from livery.workshop._declaration import (
        Additions,
        Declaration,
        DeclaredValue,
    )
    from livery.workshop._packages import Edge, Package
    from livery.workshop._phases import PhaseSpec

    # 1. _balance.static_wall_seconds.
    assert (
        _balance.static_wall_seconds(
            [
                {"jobs": "bad"},
                {"jobs": {"static": "bad"}},
                {"jobs": {"static": {"wall": True}}},
                {"jobs": {"static": {"wall": 12.0}}},
                {"jobs": {"static": {"wall": 18.0}}},
            ]
        )
        == 15.0
    )
    assert _balance.static_wall_seconds([]) == 0.0

    # 2. _step_diff_moved_globally toolchain table diff in workshop.toml.
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = []\n'
        '[toolchain.rust]\nrust-version = "1.99"\n',
        encoding="utf-8",
    )
    _write_rust_pkg(tmp_path, "packages/r", "r")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")
    sha0 = _git(tmp_path, "rev-parse", "HEAD")

    pkgs = discover_packages(tmp_path)
    fp_cache = _proved.FingerprintContext.for_root(tmp_path, pkgs)
    rust_step = _steps.StepRecord(
        step="clippy",
        phase="lint",
        run=lambda _ctx: None,
        extensions=("rust",),
        extension="rust",
    )
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = []\n'
        '[toolchain.rust]\nrust-version = "1.100"\n',
        encoding="utf-8",
    )
    assert (
        _plan._step_diff_moved_globally(  # pyright: ignore[reportPrivateUsage]
            fp_cache,
            rust_step,
            "packages/r",
            _graph.Scope((), {}),
            frozenset({"workshop.toml"}),
            sha0,
        )
        is True
    )
    assert (
        _plan._step_diff_moved_globally(  # pyright: ignore[reportPrivateUsage]
            fp_cache,
            rust_step,
            "packages/r",
            _graph.Scope((), {}),
            frozenset({"workshop.toml"}),
            "deadbeef" * 5,
        )
        is True
    )

    # 3. _selected_items_for_leg: workflow_dispatch, empty, and cold test-edge drop.
    base_pkg = _write_py_pkg(tmp_path, "packages/base_p", "base-p")
    cons_dir = tmp_path / "packages" / "cons_p"
    (cons_dir / "src" / "cons_p").mkdir(parents=True)
    (cons_dir / "src" / "cons_p" / "__init__.py").write_text("", encoding="utf-8")
    (cons_dir / "tests").mkdir(parents=True)
    (cons_dir / "tests" / "test_uses_base.py").write_text(
        "import base_p\n\ndef test_u() -> None:\n    assert base_p is not None\n",
        encoding="utf-8",
    )
    (cons_dir / "tests" / "test_local_only.py").write_text(
        "def test_l() -> None:\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    (cons_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-cons-p"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (cons_dir / "workshop.toml").write_text(
        'name = "acme-cons-p"\n'
        "[[depends]]\n"
        'path = "packages/base_p"\n'
        'kind = "test"\n'
        'floor = "0.1.0"\n'
        "[tests]\n"
        'selection = "on"\n',
        encoding="utf-8",
    )
    del base_pkg
    suites = (
        Package(
            directory=tmp_path / "packages" / "base_p",
            path="packages/base_p",
            name="acme-base-p",
            depends=(),
            extensions=("python",),
            test_selection="on",
        ),
        Package(
            directory=cons_dir,
            path="packages/cons_p",
            name="acme-cons-p",
            depends=(Edge(path="packages/base_p", kind="test", floor="0.1.0"),),
            extensions=("python",),
            test_selection="on",
        ),
    )
    items_map = {
        "test.pytest": {
            "packages/base_p": ("packages/base_p/tests/test_base_p.py",),
            "packages/cons_p": (
                "packages/cons_p/tests/test_local_only.py",
                "packages/cons_p/tests/test_uses_base.py",
            ),
        }
    }
    all_it = (
        "packages/base_p/tests/test_base_p.py",
        "packages/cons_p/tests/test_local_only.py",
        "packages/cons_p/tests/test_uses_base.py",
    )
    sel_fn = _plan._selected_items_for_leg  # pyright: ignore[reportPrivateUsage]
    assert (
        sel_fn(
            tmp_path,
            leg="test-ubuntu-latest-3.14",
            os_label="ubuntu-latest",
            version="3.14",
            suites=suites,
            items_by_step=items_map,
            all_items=(),
            escaped=frozenset(),
            run=None,
            trigger="pull-request",
        )[0]
        == ()
    )
    wd_run = RunContext(
        forge="github",
        run_id="1",
        event="workflow_dispatch",
        ref="refs/heads/main",
    )
    assert (
        sel_fn(
            tmp_path,
            leg="test-ubuntu-latest-3.14",
            os_label="ubuntu-latest",
            version="3.14",
            suites=suites,
            items_by_step=items_map,
            all_items=all_it,
            escaped=frozenset(),
            run=wd_run,
            trigger="schedule",
        )[0]
        == all_it
    )

    monkeypatch.setattr(
        _plan,
        "shadow_select_items",
        lambda *_a, **_kw: (
            _proved.ItemSelection(
                selected=all_it,
                skipped=("packages/base_p/tests/test_proved.py",),
                reasons={
                    "packages/base_p/tests/test_base_p.py": "no row",
                    "packages/cons_p/tests/test_local_only.py": "no row",
                    "packages/cons_p/tests/test_uses_base.py": "no row",
                },
                fingerprints={"packages/base_p/tests/test_proved.py": "fp123"},
            ),
            "",
        ),
    )
    monkeypatch.setattr(
        "livery.workshop._graph.cold_narrow_package_tests",
        lambda *_a, **_kw: ("packages/cons_p/tests/test_uses_base.py",),
    )
    narrowed_it, _, _, _, fps = sel_fn(
        tmp_path,
        leg="test-ubuntu-latest-3.14",
        os_label="ubuntu-latest",
        version="3.14",
        suites=suites,
        items_by_step=items_map,
        all_items=all_it,
        escaped=frozenset(),
        run=RunContext(
            forge="github",
            run_id="2",
            event="pull_request",
            ref="refs/pull/2/merge",
        ),
        trigger="pull-request",
        changed_paths=("packages/base_p/src/base_p/_tools.py",),
    )
    assert "packages/cons_p/tests/test_local_only.py" not in narrowed_it
    assert "packages/cons_p/tests/test_uses_base.py" in narrowed_it
    assert fps == {"packages/base_p/tests/test_proved.py": "fp123"}

    # 4. _ci_generate._extension_job_tools with owner, contributor, and joining_exts.
    step_nongated = _steps.StepRecord(
        step="deploy",
        phase="deploy",
        run=lambda _ctx: None,
        tools=("wrangler",),
    )
    owner_decl = Declaration(
        extension="owner",
        package="acme.owner",
        path=tmp_path / "owner.toml",
        tables={},
        additions=Additions(steps=(step_nongated,)),
        tools=("zensical",),
        target_tools={"helper": ("lychee",)},
        phases={"deploy": (step_nongated,)},
        phase_specs={"deploy": PhaseSpec("deploy", gated=False)},
        queries={"q": DeclaredValue((" extra_tool ", "zensical"))},
    )
    helper_decl = Declaration(
        extension="helper",
        package="acme.helper",
        path=tmp_path / "helper.toml",
        tables={},
        additions=Additions(),
        tools=("helper-cli",),
        target_tools={"owner": ("for-owner-cli",)},
        targets={"owner": Additions(steps=(step_nongated,))},
    )
    join_decl = Declaration(
        extension="joiner",
        package="acme.joiner",
        path=tmp_path / "join.toml",
        tables={},
        additions=Additions(),
        tools=("join-cli",),
        target_tools={"helper": ("join-for-helper",)},
    )
    fake_decls = {"owner": owner_decl, "helper": helper_decl, "joiner": join_decl}
    fake_lock = type("FakeLock", (), {"tools": {"zensical": object()}})()
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["owner", "helper"]\n',
        encoding="utf-8",
    )
    with monkeypatch.context() as m:
        m.setattr(
            "livery.workshop._contract_keys.listed_extensions",
            lambda _c: frozenset({"owner", "helper"}),
        )
        m.setattr(
            _extensions,
            "installed_declaration",
            lambda name, **_kw: fake_decls.get(name),
        )
        job_tools = _ci_generate._extension_job_tools(  # pyright: ignore[reportPrivateUsage]
            tmp_path, "owner", ("joiner", "owner"), fake_lock
        )
    assert {
        "zensical",
        "lychee",
        "wrangler",
        "for-owner-cli",
        "join-cli",
        "join-for-helper",
    } <= set(job_tools)


def test_publish_release_dists_uv_publish_and_isolated_wave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _publish.py release dist verification, uv publish, and isolated waves."""
    import json
    from types import SimpleNamespace

    from livery.footman import Failed
    from livery.workshop import _lifecycle, _publish
    from livery.workshop._registries import RegistryTarget

    origin = tmp_path / "origin.git"
    ws = tmp_path / "ws"
    ws.mkdir()
    _git(tmp_path, "init", "--bare", "-q", str(origin))

    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python"]\n\n'
        "[[registries.python]]\n"
        'url = "https://pypi.example/simple"\n'
        'publish = "https://pypi.example/legacy"\n',
        encoding="utf-8",
    )
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "acme"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    pkg_a = _write_py_pkg(ws, "packages/alpha", "alpha")
    pkg_b = _write_py_pkg(ws, "packages/beta", "beta", depends=("packages/alpha",))
    (pkg_b / "workshop.toml").write_text(
        'name = "acme-beta"\n'
        "[release]\n"
        "publish = false\n"
        "[[depends]]\n"
        'path = "packages/alpha"\n'
        'kind = "runtime"\n'
        'floor = "0.1.0"\n',
        encoding="utf-8",
    )

    manifest_payload = {
        "members": [
            {"dir": "packages/alpha", "name": "acme-alpha", "version": "0.1.0"},
            {"dir": "packages/beta", "name": "acme-beta", "version": "0.1.0"},
        ]
    }
    _git(ws, "init", "-q", "-b", "main")
    _git(ws, "remote", "add", "origin", str(origin))
    _git(ws, "add", ".")
    _git(
        ws,
        "commit",
        "-q",
        "-m",
        f"chore(release): release\n\nRelease-Manifest: {json.dumps(manifest_payload)}",
    )
    _git(ws, "push", "-q", "-u", "origin", "main")
    head = _git(ws, "rev-parse", "HEAD")

    # 1. verify_release refusals and success.
    with pytest.raises(Failed, match="does not match"):
        _publish.verify_release(ws, "bad-tag")
    with pytest.raises(Failed, match="not a workspace package"):
        _publish.verify_release(ws, "packages/ghost/v0.1.0")
    with pytest.raises(Failed, match="floors must name released versions"):
        _publish.verify_release(ws, "packages/beta/v0.1.0", isolated=True)
    with pytest.raises(Failed, match=r"tag says 0\.9\.0"):
        _publish.verify_release(ws, "packages/alpha/v0.9.0", isolated=True)
    plan_ok = _publish.verify_release(
        ws,
        "packages/beta/v0.1.0",
        coreleased=frozenset({"packages/alpha/v0.1.0"}),
        isolated=True,
    )
    assert plan_ok.version == "0.1.0"

    # 2. build_release_dists & verify_release_dists error branches and success.
    with pytest.raises(Failed, match=r"missing packages/\.release-dists\.json"):
        _publish.verify_release_dists(ws, head)

    def _fake_build(package: Any, _root: Path, *, epoch: int = 0) -> None:
        del epoch
        d = package.directory / "dist"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{package.name.replace('-', '_')}-0.1.0-py3-none-any.whl").write_bytes(
            b"wheel-bytes"
        )

    monkeypatch.setattr(_lifecycle, "build_release", _fake_build)
    manifest_file = _publish.build_release_dists(ws, ref=head)
    assert manifest_file.is_file()
    verified = _publish.verify_release_dists(ws, head)
    assert "packages/alpha" in verified

    # Ref mismatch, digest mismatch, missing file, malformed JSON.
    with pytest.raises(Failed, match="refusing mismatched artifacts"):
        _publish.verify_release_dists(ws, "0" * 40)
    whl = next((pkg_a / "dist").glob("*.whl"))
    whl.write_bytes(b"tampered")
    with pytest.raises(Failed, match="digest mismatch"):
        _publish.verify_release_dists(ws, head)
    whl.unlink()
    with pytest.raises(Failed, match="missing built distribution"):
        _publish.verify_release_dists(ws, head)
    whl.write_bytes(b"wheel-bytes")
    assert _publish.verify_release_dists(ws, head)

    # 3. _uv_publish_dists: missing url, oidc success, duplicate tolerated, error fails.
    pkgs_ws = {p.path: p for p in discover_packages(ws)}
    alpha_pkg = pkgs_ws["packages/alpha"]
    with pytest.raises(Failed, match="no publish address"):
        _publish._uv_publish_dists(alpha_pkg, index_url="", token="")  # pyright: ignore[reportPrivateUsage]

    with monkeypatch.context() as m:
        m.setattr(
            subprocess,
            "run",
            lambda cmd, **kw: (
                SimpleNamespace(returncode=0, stdout="ok", stderr="")
                if cmd[0] == "uv"
                else subprocess.CompletedProcess(cmd, 0, "", "")
            ),
        )
        assert (
            _publish._uv_publish_dists(  # pyright: ignore[reportPrivateUsage]
                alpha_pkg,
                index_url="https://pypi.example/legacy",
                token="",
                oidc=True,
            )
            is True
        )
        m.setattr(
            subprocess,
            "run",
            lambda cmd, **kw: SimpleNamespace(
                returncode=1, stdout="", stderr="File already exists"
            ),
        )
        assert (
            _publish._uv_publish_dists(  # pyright: ignore[reportPrivateUsage]
                alpha_pkg, index_url="https://pypi.example/legacy", token="tok"
            )
            is False
        )
        m.setattr(
            subprocess,
            "run",
            lambda cmd, **kw: SimpleNamespace(
                returncode=1, stdout="", stderr="500 boom"
            ),
        )
        with pytest.raises(Failed, match="uv publish"):
            _publish._uv_publish_dists(  # pyright: ignore[reportPrivateUsage]
                alpha_pkg, index_url="https://pypi.example/legacy", token="tok"
            )

    class _FakeReg:
        def __init__(self) -> None:
            self.served: dict[str, tuple[str, ...]] = {}

        def versions(self, name: str) -> tuple[str, ...]:
            return self.served.get(name, ())

    fake_reg = _FakeReg()
    uploaded: list[str] = []

    def _uploader(pkg: Any, url: str, tok: str) -> bool:
        assert url == "https://pypi.example/legacy"
        assert tok == "sec"
        uploaded.append(pkg.name)
        fake_reg.served[pkg.name] = ("0.1.0",)
        return True

    monkeypatch.setattr(
        "livery.workshop._registries.resolve_registries",
        lambda *_a, **_kw: (
            RegistryTarget(
                kind="python",
                url="https://pypi.example/simple",
                publish_url="https://pypi.example/legacy",
            ),
        ),
    )
    with pytest.raises(Failed, match="carries no Changelog-At line"):
        _publish.isolated_publish_wave(
            ws,
            ref=head,
            index_url="https://pypi.example/legacy",
            token="sec",
            registry_for=lambda _p: fake_reg,
            uploader=_uploader,
            probe_timeout=1.0,
            probe_poll=0.01,
        )
    monkeypatch.setattr(_publish, "movement_check", lambda *_a, **_kw: None)
    outcome = _publish.isolated_publish_wave(
        ws,
        ref=head,
        index_url="https://pypi.example/legacy",
        token="sec",
        registry_for=lambda _p: fake_reg,
        uploader=_uploader,
        probe_timeout=1.0,
        probe_poll=0.01,
    )
    assert [r.package.name for r in outcome.receipts] == ["acme-alpha", "acme-beta"]
    assert uploaded == ["acme-alpha", "acme-beta"]

    # Re-running receipts_only=True when already tagged and served is idempotent.
    outcome2 = _publish.isolated_publish_wave(
        ws,
        ref=head,
        index_url="https://pypi.example/legacy",
        token="sec",
        registry_for=lambda _p: fake_reg,
        receipts_only=True,
    )
    assert len(outcome2.receipts) == 2


def test_provenance_classify_channels_and_explain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cover classify_channels, _computed, and explain provenance branches."""
    from livery.footman import Failed
    from livery.toolroom import DEFAULT_ENV_DIR
    from livery.workshop import _provenance
    from livery.workshop._declaration import DeclaredOutput, DeclMeta, Reference

    assert _provenance.classify_channels(tmp_path, ()) == {}

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python", "ruff"]\n',
        encoding="utf-8",
    )
    _write_py_pkg(tmp_path, "packages/a", "a")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")

    fake_comp = DeclMeta(
        path=tmp_path / "ext.toml",
        requires=(),
        dormant_until="",
        platform_neutral=True,
        tools=(),
        target_tools={},
        for_targets=frozenset(),
        categories=(),
        env=(),
        fragments=(
            DeclaredOutput(
                target=".computed-root.toml",
                render=Reference("acme.ext", "render"),
                local=False,
            ),
            DeclaredOutput(
                target=".local-dir/",
                render=Reference("acme.ext", "render_local"),
                local=True,
            ),
        ),
        target_fragments={},
    )
    with monkeypatch.context() as m:
        m.setattr(
            "livery.workshop._shipped_files.delivery_order",
            lambda _r: ("custom_comp",),
        )
        m.setattr(
            _extensions,
            "_installed_meta",
            lambda name: fake_comp if name == "custom_comp" else None,
        )
        m.setattr(
            "livery.workshop._fragment_engine.local_receipts",
            lambda _r: frozenset({".local-dir/managed.txt"}),
        )
        m.setattr(
            _provenance,
            "emitted_paths",
            lambda _r: frozenset({".github/workflows/ci.yml"}),
        )
        m.setattr(
            "livery.workshop._fragment_engine.package_files",
            lambda: frozenset({"pyproject.toml"}),
        )
        sample_paths = (
            f"{DEFAULT_ENV_DIR}/bin/ruff",
            ".workshop/graphs/g.json",
            ".workshop/fragments/f.toml",
            ".workshop/other.json",
            ".computed-root.toml",
            ".local-dir/managed.txt",
            ".local-dir/mine.txt",
            ".github/workflows/ci.yml",
            "README.md",
            ".workshop-rendered",
            "workshop.toml",
            ".repo.env",
            "uv.lock",
            "packages/a/.workshop-rendered",
            "packages/a/pyproject.toml",
            "packages/a/src/a/content/item.txt",
            "packages/a/src/a/_tools.py",
            "notes/design.md",
        )
        classified = _provenance.classify_channels(tmp_path, sample_paths)

        assert classified[f"{DEFAULT_ENV_DIR}/bin/ruff"] == "checkout state"
        assert classified[".workshop/graphs/g.json"] == "toolchain"
        assert classified[".workshop/fragments/f.toml"] == "extension fragment"
        assert classified[".workshop/other.json"] == "checkout state"
        assert classified[".computed-root.toml"] == "computed"
        assert classified[".local-dir/managed.txt"] == "materialised"
        assert classified[".local-dir/mine.txt"] == "yours"
        assert classified[".github/workflows/ci.yml"] == "generated"
        assert classified["README.md"] == "starter"
        assert classified[".workshop-rendered"] == "receipts"
        assert classified["workshop.toml"] == "contract"
        assert classified[".repo.env"] == "environment"
        assert classified["uv.lock"] == "toolchain"
        assert classified["packages/a/.workshop-rendered"] == "receipts"
        assert classified["packages/a/pyproject.toml"] == "rendered"
        assert classified["packages/a/src/a/content/item.txt"] == "extension-content"
        assert classified["packages/a/src/a/_tools.py"] == "yours"
        assert classified["notes/design.md"] == "yours"

        # _computed without and with _workspace_scan_cache.
        p_comp = _provenance._computed(tmp_path, Path(".computed-root.toml"))  # pyright: ignore[reportPrivateUsage]
        assert p_comp is not None and p_comp.channel == "computed"
        p_mat = _provenance._computed(tmp_path, Path(".local-dir/managed.txt"))  # pyright: ignore[reportPrivateUsage]
        assert p_mat is not None and p_mat.channel == "materialised"
        p_mine = _provenance._computed(tmp_path, Path(".local-dir/mine.txt"))  # pyright: ignore[reportPrivateUsage]
        assert p_mine is not None and p_mine.channel == "yours"

    # explain task branches.
    with pytest.raises(Failed, match="name a file"):
        _provenance.explain("")
    with monkeypatch.context() as m:
        m.setattr(_provenance, "workspace_root", lambda: None)
        assert _provenance._tracked_paths() == []  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(Failed, match="no workspace"):
            _provenance.explain("workshop.toml")

    with monkeypatch.context() as m:
        m.setattr(_provenance, "workspace_root", lambda: tmp_path)
        assert "workshop.toml" in _provenance._tracked_paths()  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(Failed, match="outside this workspace"):
            _provenance.explain(str(tmp_path.parent / "outside_abs.txt"))
        with pytest.raises(Failed, match="outside this workspace"):
            _provenance.explain("../outside.txt")
        _provenance.explain("workshop.toml")
        out_file = capsys.readouterr().out
        assert "contract" in out_file
        if (
            _provenance._declared_step(tmp_path, "lint.ruff")  # pyright: ignore[reportPrivateUsage]
            is not None
        ):
            _provenance.explain("lint.ruff")
            assert capsys.readouterr().out


def test_new_project_toolroom_overrides_parse_answer_and_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _new_project toolroom overrides, _parse_answer, and _sweep helpers."""
    from types import SimpleNamespace

    from livery.footman import Failed
    from livery.workshop import _new_project, _sweep

    # 1. _apply_toolroom_overrides across missing/existing [toolroom] shapes.
    contract = tmp_path / "workshop.toml"
    contract.write_text('[workspace]\nname = "acme"\n', encoding="utf-8")
    _new_project._apply_toolroom_overrides(contract)  # pyright: ignore[reportPrivateUsage]
    assert "[toolroom]" not in contract.read_text("utf-8")

    _new_project._apply_toolroom_overrides(  # pyright: ignore[reportPrivateUsage]
        contract,
        toolroom_index="https://idx.example/1",
        toolroom_index_key="KEY1",
    )
    t1 = contract.read_text("utf-8")
    assert "[toolroom]" in t1
    assert 'index = "https://idx.example/1"' in t1
    assert 'index-key = "KEY1"' in t1

    # Update existing index and index-key in place before another table.
    contract.write_text(
        '[workspace]\nname = "acme"\n\n[toolroom]\nindex = "old"\n\n[ci]\n',
        encoding="utf-8",
    )
    _new_project._apply_toolroom_overrides(  # pyright: ignore[reportPrivateUsage]
        contract,
        toolroom_index="https://idx.example/2",
        toolroom_index_key="KEY2",
    )
    t2 = contract.read_text("utf-8")
    assert 'index = "https://idx.example/2"' in t2
    assert 'index-key = "KEY2"' in t2

    # Existing [toolroom] with index-key only, then adding index and updating key.
    contract.write_text(
        '[workspace]\nname = "acme"\n\n[toolroom]\ncomment_key = 1\n',
        encoding="utf-8",
    )
    _new_project._apply_toolroom_overrides(  # pyright: ignore[reportPrivateUsage]
        contract,
        toolroom_index_key="KEY3",
    )
    _new_project._apply_toolroom_overrides(  # pyright: ignore[reportPrivateUsage]
        contract,
        toolroom_index="https://idx.example/3",
        toolroom_index_key="KEY4",
    )
    t3 = contract.read_text("utf-8")
    assert 'index = "https://idx.example/3"' in t3
    assert 'index-key = "KEY4"' in t3

    # 2. _parse_answer and _clone_url.
    pa = _new_project._parse_answer  # pyright: ignore[reportPrivateUsage]
    assert pa("yes", kind="bool") is True
    assert pa("0", kind="bool") is False
    with pytest.raises(Failed, match="expected a bool"):
        pa("maybe", kind="bool")
    assert pa("42", kind="int") == 42
    with pytest.raises(Failed, match="expected an int"):
        pa("nan", kind="int")
    assert pa("true", kind="str") == "true"
    assert pa("true") is True
    assert pa("false") is False
    assert pa("-17") == -17
    assert pa("plain") == "plain"

    assert (
        _new_project._clone_url("github", "", "org", "repo")  # pyright: ignore[reportPrivateUsage]
        == "https://github.com/org/repo.git"
    )
    with pytest.raises(Failed, match="forge needs a URL"):
        _new_project._clone_url("gitea", "", "org", "repo")  # pyright: ignore[reportPrivateUsage]

    with pytest.raises(Failed, match="answer name"):
        _new_project.set_answer(tmp_path, "123-bad", "val")

    # 3. _sweep object size, lock probes, worktree gitdirs, and cruft pruning.
    repo = tmp_path / "sweep_repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")

    dot_git = repo / ".git"
    pack_dir = dot_git / "objects" / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "pack-test.pack").write_bytes(b"0" * 128)
    assert _sweep._objects_disk_bytes(dot_git / "objects") >= 128  # pyright: ignore[reportPrivateUsage]
    assert (_sweep._reachable_disk_bytes(repo) or 0) > 0  # pyright: ignore[reportPrivateUsage]

    gitdirs = _sweep._worktree_gitdirs(repo, dot_git)  # pyright: ignore[reportPrivateUsage]
    assert gitdirs is not None and dot_git.resolve() in gitdirs
    assert _sweep._dir_has_lock(tmp_path / "missing_dir") is False  # pyright: ignore[reportPrivateUsage]
    assert _sweep._has_any_lock(dot_git, gitdirs) is False  # pyright: ignore[reportPrivateUsage]

    (dot_git / "gc.pid").write_text("123\n", encoding="utf-8")
    assert _sweep._has_any_lock(dot_git, gitdirs) is True  # pyright: ignore[reportPrivateUsage]
    (dot_git / "gc.pid").unlink()
    (dot_git / "refs" / "heads" / "branch.lock").write_text("", encoding="utf-8")
    assert _sweep._has_any_lock(dot_git, gitdirs) is True  # pyright: ignore[reportPrivateUsage]
    (dot_git / "refs" / "heads" / "branch.lock").unlink()

    cache_d = tmp_path / "cache_d"
    cache_d.mkdir()
    with monkeypatch.context() as m:
        m.setattr(_sweep, "CRUFT_MIN_OBJECTS_BYTES", 10)
        m.setattr(_sweep, "CRUFT_MIN_UNREACHABLE_BYTES", 10)
        m.setattr(_sweep, "_objects_disk_bytes", lambda _p: 50 * 1024 * 1024)
        m.setattr(_sweep, "_reachable_disk_bytes", lambda _r: 1024)
        dry_lines = _sweep.prune_unreachable_objects(
            repo, dry_run=True, cache_dir=cache_d
        )
        assert len(dry_lines) == 1 and "would prune" in dry_lines[0]
        real_call = git.call
        m.setattr(
            git,
            "call",
            lambda _r, *args, **_kw: (
                SimpleNamespace(code=0, stdout="", stderr="")
                if args and args[0] in ("repack", "prune")
                else real_call(_r, *args, **_kw)
            ),
        )
        m.setattr(_sweep, "_is_checkout_idle", lambda *_a: True)
        live_lines = _sweep.prune_unreachable_objects(
            repo, dry_run=False, cache_dir=cache_d
        )
        assert len(live_lines) == 1 and "pruned" in live_lines[0]


def test_plan_pr_and_queue_narrowing_policy_and_matrix_clamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _pr_narrowing, _queue_narrowing, _policy_for_run, and matrix clamping."""
    origin = tmp_path / "origin.git"
    ws = tmp_path / "ws"
    ws.mkdir()
    _git(tmp_path, "init", "--bare", "-q", str(origin))

    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python"]\n',
        encoding="utf-8",
    )
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "acme"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    pkg_a = _write_py_pkg(ws, "packages/a", "a")
    _write_py_pkg(ws, "packages/b", "b")
    _git(ws, "init", "-q", "-b", "main")
    _git(ws, "remote", "add", "origin", str(origin))
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "init")
    _git(ws, "push", "-q", "-u", "origin", "main")
    base_sha = _git(ws, "rev-parse", "HEAD")

    (pkg_a / "src" / "a" / "_tools.py").write_text(
        "def run() -> int:\n    return 2\n", encoding="utf-8"
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "edit a")
    head_sha = _git(ws, "rev-parse", "HEAD")

    pkgs = discover_packages(ws)

    # 1. _pr_narrowing & _queue_narrowing.
    assert _plan._pr_narrowing(ws, pkgs, None) == (None, ())  # pyright: ignore[reportPrivateUsage]
    pr_run = RunContext(
        forge="github",
        run_id="50",
        event="pull_request",
        ref="refs/pull/5/merge",
        base_ref="main",
        head_sha=head_sha,
    )
    narrow_pr, pr_paths = _plan._pr_narrowing(ws, pkgs, pr_run)  # pyright: ignore[reportPrivateUsage]
    assert pr_paths == ("packages/a/src/a/_tools.py",)
    assert narrow_pr is not None or pr_paths

    assert _plan._queue_changed_paths(ws, "") is None  # pyright: ignore[reportPrivateUsage]
    assert _plan._queue_changed_paths(ws, base_sha) == (  # pyright: ignore[reportPrivateUsage]
        "packages/a/src/a/_tools.py",
    )
    prov = _proved.BatchProvenance(
        batch_id="b1",
        branch="livery-queue/main/1",
        base_sha=base_sha,
        members=(5,),
    )
    q_run = RunContext(
        forge="github",
        run_id="51",
        event="push",
        ref="refs/heads/livery-queue/main/1",
        head_ref="livery-queue/main/1",
        head_sha=head_sha,
    )
    _narrow_q, q_paths = _plan._queue_narrowing(  # pyright: ignore[reportPrivateUsage]
        ws, pkgs, q_run, prov=prov
    )
    assert q_paths == ("packages/a/src/a/_tools.py",)

    # 2. _policy_for_run across schedule, queue push, and pull_request.
    sched_run = RunContext(
        forge="github",
        run_id="52",
        event="schedule",
        ref="refs/heads/main",
    )
    pol_sched, _, _ = _plan._policy_for_run(  # pyright: ignore[reportPrivateUsage]
        ws, pkgs, sched_run, store=None, batch_prov=None
    )
    assert pol_sched.platform_neutral_mode == "all"
    assert pol_sched.use_proved is False

    pol_q, _, q_raw = _plan._policy_for_run(  # pyright: ignore[reportPrivateUsage]
        ws, pkgs, q_run, store=None, batch_prov=prov
    )
    assert pol_q.before_ref == base_sha
    assert q_raw == ("packages/a/src/a/_tools.py",)

    pol_pr, _, pr_raw = _plan._policy_for_run(  # pyright: ignore[reportPrivateUsage]
        ws, pkgs, pr_run, store=None, batch_prov=None
    )
    assert pol_pr.before_ref == base_sha
    assert pr_raw == ("packages/a/src/a/_tools.py",)

    # 3. _clamp_matrix_shards > 256 jobs & LegPlan round-trip serialization.
    counts = {
        ("ubuntu-latest", "3.14"): 150,
        ("windows-latest", "3.14"): 150,
    }
    clamped, notes = _plan._clamp_matrix_shards(  # pyright: ignore[reportPrivateUsage]
        ["ubuntu-latest", "windows-latest"], ("3.14",), counts
    )
    assert sum(clamped.values()) <= _plan.MAX_GITHUB_MATRIX_JOBS
    assert notes

    for sc in ("full", "affected", "nothing", "unknown"):
        lp = _plan.LegPlan.from_dict(
            {
                "leg": "test-ubuntu-latest-3.14",
                "runner": "ubuntu-latest",
                "version": "3.14",
                "shards": 2,
                "scope": sc,
                "selected_items": {"test.pytest": ["a.py"]},
                "skipped_fingerprints": {"test.pytest": {"b.py": "fp"}},
                "durations": {"a.py": 1.5},
            }
        )
        d = lp.to_dict()
        assert d["shards"] == 2


def test_tokens_role_ladders_and_ci_git_push_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover resolve_role_token ladders, app fallback, and CI git push config."""
    import os

    from livery.workshop import _tokens

    _tokens.clear_app_auth_cache()
    ws = tmp_path / "ws"
    ws.mkdir()
    _git(ws, "init", "-q", "-b", "main")
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[forge.identity.automation]\nsource = "app"\napp-id = 42\n'
        'secret = "CUSTOM_APP_PEM"\n\n'
        '[forge.identity.admin]\nsource = "token"\nsecret = "CUSTOM_ADMIN_TOK"\n\n'
        '[forge.identity.org]\nsource = "token"\nsecret = "CUSTOM_ORG_TOK"\n',
        encoding="utf-8",
    )

    with monkeypatch.context() as m:
        for var in list(os.environ):
            if var.startswith(("FORGE_", "GITHUB_", "GH_", "CUSTOM_")):
                m.delenv(var, raising=False)

        # App source without PEM: ("", "") in CI, falls back to forge_token on desk.
        assert _tokens.resolve_role_token(ws, "automation", ci=True) == ("", "")
        m.setenv("FORGE_TOKEN", "desk-fg-tok")
        assert _tokens.resolve_role_token(ws, "automation", ci=False) == (
            "desk-fg-tok",
            "FORGE_TOKEN",
        )
        assert _tokens.connect_role_github_app(ws, "automation") == (None, "")

        # Token source custom secret vs canonical fallback for admin, org, automation.
        m.setenv("FORGE_ADMIN_TOKEN", "canon-admin")
        assert _tokens.resolve_role_token(ws, "admin", ci=False) == (
            "canon-admin",
            "FORGE_ADMIN_TOKEN",
        )
        m.setenv("CUSTOM_ADMIN_TOK", "cust-admin")
        assert _tokens.resolve_role_token(ws, "admin", ci=False) == (
            "cust-admin",
            "CUSTOM_ADMIN_TOK",
        )

        m.setenv("FORGE_ORG_TOKEN", "canon-org")
        assert _tokens.resolve_role_token(ws, "org", ci=False) == (
            "canon-org",
            "FORGE_ORG_TOKEN",
        )
        m.setenv("CUSTOM_ORG_TOK", "cust-org")
        assert _tokens.resolve_role_token(ws, "org", ci=False) == (
            "cust-org",
            "CUSTOM_ORG_TOK",
        )

        # configure_ci_git_push_token: non-CI, missing remote, ssh, and https remote.
        m.setattr(_tokens, "in_ci", lambda: False)
        _tokens.configure_ci_git_push_token(ws, "tok123")
        m.setattr(_tokens, "in_ci", lambda: True)
        _tokens.configure_ci_git_push_token(ws, "")
        _tokens.configure_ci_git_push_token(ws, "tok123")
        _git(ws, "remote", "add", "origin", "git@github.com:acme/repo.git")
        _tokens.configure_ci_git_push_token(ws, "tok123")
        m.setenv("RUNNER_TEMP", str(tmp_path / "rt"))
        _git(ws, "remote", "set-url", "origin", "https://github.com/acme/repo.git")
        _tokens.configure_ci_git_push_token(ws, "tok123")
        _tokens.configure_ci_git_push_token(ws, "tok456")
        cfg_val = _git(
            ws,
            "config",
            "--includes",
            "--get",
            "http.https://github.com/.extraheader",
        )
        assert "AUTHORIZATION: basic" in cfg_val


def test_credentials_ladders_and_rebase_lock_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _credentials discovery/ladders and _rebase lock conflict resolution."""
    import os
    from types import SimpleNamespace

    from livery.footman import Failed
    from livery.workshop import _credentials, _rebase
    from livery.workshop._queries import WorkspaceLock

    # 1. _credentials helpers, all_credentials, and _check_desk_ladder.
    assert "gitlab.com" in _credentials._create_url("gitlab", "", "token")  # pyright: ignore[reportPrivateUsage]
    assert _credentials._oidc_active_for_extension({}, "") is False  # pyright: ignore[reportPrivateUsage]
    assert (
        _credentials._oidc_active_for_extension(  # pyright: ignore[reportPrivateUsage]
            {"python": {"trusted-publishing": True}}, "python"
        )
        is True
    )
    assert (
        _credentials._oidc_active_for_extension(  # pyright: ignore[reportPrivateUsage]
            {"registries": {"python": [{"oidc": True}]}}, "python"
        )
        is True
    )
    assert "protected" in _credentials._ci_scope_label("gitlab", "")  # pyright: ignore[reportPrivateUsage]
    assert "unscoped" in _credentials._ci_scope_label("gitea", "")  # pyright: ignore[reportPrivateUsage]
    assert "publish" in _credentials._ci_scope_label("github", "publish")  # pyright: ignore[reportPrivateUsage]
    assert _credentials._ci_scope_label("github", "") == "protected environment"  # pyright: ignore[reportPrivateUsage]

    cws = tmp_path / "cws"
    cws.mkdir()
    (cws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = []\n\n'
        '[forge]\nkind = "gitlab"\nowner = "acme"\nurl = "https://gl.example"\n\n'
        "[[registries.python]]\n"
        'url = "https://idx1.example/simple"\n'
        'publish = "https://idx1.example/legacy"\n'
        'token-env = "REG_TOK_1"\n'
        "oidc = true\n\n"
        "[[registries.python]]\n"
        'url = "https://idx2.example/simple"\n'
        'publish = "https://idx2.example/legacy"\n'
        'token-env = "REG_TOK_2"\n',
        encoding="utf-8",
    )
    fake_ext_spec = SimpleNamespace(
        name="custom-cred",
        extension="python",
        access="admin",
        optional=True,
        env_var="CUST_ENV",
        secret_name="CUST_SEC",
        doc="",
        create="https://example.com",
    )
    with monkeypatch.context() as m:
        for var in list(os.environ):
            if var.startswith(("FORGE_", "GITHUB_", "GH_", "CUST_", "REG_")):
                m.delenv(var, raising=False)
        m.setattr(
            "livery.workshop._triggers.declared_credentials",
            lambda: (fake_ext_spec,),
        )
        creds = _credentials.all_credentials(cws)
        by_name = {c.name: c for c in creds}
        assert "deploy-key" in by_name
        assert by_name["custom-cred"].source == "oidc"
        assert by_name["registry-python-1"].source == "oidc"
        assert by_name["registry-python-2"].source == "token"

        # _check_desk_ladder: unset, reads_as != secret, FORGE_TOKEN & GITHUB_TOKEN.
        m.setattr(_credentials, "in_ci", lambda: False)
        assert _credentials._check_desk_ladder(  # pyright: ignore[reportPrivateUsage]
            by_name["custom-cred"], forge_kind="github", forge_url=""
        ) == (False, "unset", False)
        m.setenv("CUST_ENV", "v1")
        assert (
            _credentials._check_desk_ladder(  # pyright: ignore[reportPrivateUsage]
                by_name["custom-cred"], forge_kind="github", forge_url=""
            )[0]
            is True
        )
        m.setenv("FORGE_TOKEN", "ftok")
        assert (
            _credentials._check_desk_ladder(  # pyright: ignore[reportPrivateUsage]
                by_name["admin"], forge_kind="github", forge_url=""
            )[2]
            is True
        )
        m.delenv("FORGE_TOKEN")
        m.setenv("GITHUB_TOKEN", "ghtok")
        assert _credentials._check_desk_ladder(  # pyright: ignore[reportPrivateUsage]
            by_name["automation"], forge_kind="github", forge_url=""
        ) == (True, "fallback via GITHUB_TOKEN", True)

    # 2. _rebase.resolve_generated_conflicts lock and extension-lock branches.
    rws = tmp_path / "rws"
    rws.mkdir()
    _git(rws, "init", "-q", "-b", "main")
    (rws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = []\n', encoding="utf-8"
    )
    (rws / "pyproject.toml").write_text(
        '[project]\nname = "acme"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (rws / "Cargo.toml").write_text(
        '[package]\nname = "acme"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (rws / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (rws / "Cargo.lock").write_text("version = 3\n", encoding="utf-8")
    _git(rws, "add", ".")
    _git(rws, "commit", "-q", "-m", "init")

    # Stage manifest modifications so refresh_non_conflict_lock and refresh_ext trigger!
    (rws / "pyproject.toml").write_text(
        '[project]\nname = "acme"\nversion = "0.2.0"\n', encoding="utf-8"
    )
    (rws / "Cargo.toml").write_text(
        '[package]\nname = "acme"\nversion = "0.2.0"\n', encoding="utf-8"
    )
    _git(rws, "add", "pyproject.toml", "Cargo.toml")

    def _fail_write(_r: Path, *, offline: bool = False) -> None:
        del offline
        raise Failed("cargo lock boom")

    def _ok_write(r: Path, *, offline: bool = False) -> None:
        del offline
        (r / "Cargo.lock").write_text("version = 4\n", encoding="utf-8")

    with monkeypatch.context() as m:
        m.setattr(
            "livery.workshop._uv.run_uv",
            lambda *_a, **_kw: (_ for _ in ()).throw(Failed("uv lock boom")),
        )
        m.setattr(
            _rebase,
            "_extension_locks",
            lambda *_a, **_kw: (
                WorkspaceLock(
                    "Cargo.lock",
                    "Cargo.toml",
                    _fail_write,
                    stale=lambda _p: (),
                    affected=lambda *_af: None,
                ),
            ),
        )
        step_fail = _rebase.resolve_generated_conflicts(rws, ())
        skipped_names = dict(step_fail.skipped)
        assert "uv.lock" in skipped_names
        assert "Cargo.lock" in skipped_names

    with monkeypatch.context() as m:
        m.setattr(
            "livery.workshop._uv.run_uv",
            lambda *_a, **_kw: (rws / "uv.lock").write_text(
                "version = 2\n", encoding="utf-8"
            ),
        )
        m.setattr(
            _rebase,
            "_extension_locks",
            lambda *_a, **_kw: (
                WorkspaceLock(
                    "Cargo.lock",
                    "Cargo.toml",
                    _ok_write,
                    stale=lambda _p: (),
                    affected=lambda *_af: None,
                ),
            ),
        )
        step_ok = _rebase.resolve_generated_conflicts(rws, ())
        assert "uv.lock" in step_ok.resolved
        assert "Cargo.lock" in step_ok.resolved


def test_sparse_forge_lane_and_words_explained_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _sparse helpers, _forge_lane roles, and _words.explained branches."""
    import os
    from types import SimpleNamespace

    from livery.footman import Failed
    from livery.workshop import _forge_lane, _sparse, _words
    from livery.workshop._packages import Package

    # 1. _sparse pure helpers and crate-submanifest materialization.
    assert _sparse._prefix_relative_path("/abs/p") == "/abs/p"  # pyright: ignore[reportPrivateUsage]
    assert _sparse._prefix_relative_path("C:/win/p") == "C:/win/p"  # pyright: ignore[reportPrivateUsage]
    assert _sparse._prefix_relative_path("../../../already") == "../../../already"  # pyright: ignore[reportPrivateUsage]
    assert _sparse._prefix_relative_path("./packages/a") == "../../packages/a"  # pyright: ignore[reportPrivateUsage]
    assert _sparse._rewrite_source_entry([{"path": "packages/a"}, "raw"]) == [  # pyright: ignore[reportPrivateUsage]
        {"path": "../../packages/a"},
        "raw",
    ]
    assert _sparse._toml_value(True) == "true"  # pyright: ignore[reportPrivateUsage]
    assert _sparse._toml_value(3.5) == "3.5"  # pyright: ignore[reportPrivateUsage]
    assert _sparse._toml_value(["x", 1]) == '["x", 1]'  # pyright: ignore[reportPrivateUsage]
    assert _sparse._toml_value({}) == "{}"  # pyright: ignore[reportPrivateUsage]
    assert _sparse._toml_value({"a.b": "v"}) == '{ "a.b" = "v" }'  # pyright: ignore[reportPrivateUsage]
    assert _sparse._toml_value(object()).startswith('"')  # pyright: ignore[reportPrivateUsage]

    assert _sparse._format_cone_summary(["a", "b"]) == "a, b"  # pyright: ignore[reportPrivateUsage]
    assert "and 2 more" in _sparse._format_cone_summary(  # pyright: ignore[reportPrivateUsage]
        ["p1", "p2", "p3", "p4", "p5", "p6", "p7"]
    )
    assert _sparse._format_bytes(512) == "512 B"  # pyright: ignore[reportPrivateUsage]
    assert _sparse._format_bytes(2048) == "2.0 KiB"  # pyright: ignore[reportPrivateUsage]
    assert _sparse._format_bytes(3 * 1024 * 1024) == "3.0 MiB"  # pyright: ignore[reportPrivateUsage]
    assert _sparse._format_bytes(4 * 1024**3) == "4.0 GiB"  # pyright: ignore[reportPrivateUsage]

    assert _sparse._tree_bytes(tmp_path / "nope") == 0  # pyright: ignore[reportPrivateUsage]
    tdir = tmp_path / "tdir"
    (tdir / "sub").mkdir(parents=True)
    (tdir / "sub" / "f.bin").write_bytes(b"abcdefgh")
    (tdir / "link").symlink_to(tdir / "sub" / "f.bin")
    assert _sparse._tree_bytes(tdir) == 8  # pyright: ignore[reportPrivateUsage]

    (_sparse.sparse_dir(tmp_path)).mkdir(parents=True, exist_ok=True)
    _sparse.cleanup_uv_projection(tmp_path)
    assert not _sparse.sparse_dir(tmp_path).exists()

    with monkeypatch.context() as m:
        m.setattr(_sparse, "workspace_root", lambda: None)
        with pytest.raises(Failed, match="no workspace"):
            _sparse._require_workspace_git()  # pyright: ignore[reportPrivateUsage]
        empty_git = tmp_path / "empty_git"
        empty_git.mkdir()
        _git(empty_git, "init", "-q", "-b", "main")
        m.setattr(_sparse, "workspace_root", lambda: empty_git)
        with pytest.raises(Failed, match="at least one commit"):
            _sparse._require_workspace_git()  # pyright: ignore[reportPrivateUsage]

    crate_pkg_dir = tmp_path / "packages" / "rust_multi"
    (crate_pkg_dir / "crates" / "core").mkdir(parents=True)
    (crate_pkg_dir / "crates" / "core" / "Cargo.toml").write_text(
        '[package]\nname = "c"\n', encoding="utf-8"
    )
    (crate_pkg_dir / "crates" / "note.txt").write_text("hi\n", encoding="utf-8")
    rust_pkg = Package(
        directory=crate_pkg_dir,
        path="packages/rust_multi",
        name="c",
        depends=(),
        extensions=("rust_fake",),
    )
    with monkeypatch.context() as m:
        m.setattr(
            "livery.workshop._composition.extension_set",
            lambda _p: ("missing_ext", "rust_fake"),
        )
        m.setattr(
            _extensions,
            "_installed_meta",
            lambda n: (
                SimpleNamespace(manifests=("Cargo.toml",)) if n == "rust_fake" else None
            ),
        )
        assert _sparse.is_package_materialized(rust_pkg) is True

    # 2. _forge_lane role connection ladders and CI refusals.
    fws = tmp_path / "fws"
    fws.mkdir()
    (fws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = []\n', encoding="utf-8"
    )
    with pytest.raises(Failed, match="must carry kind and owner"):
        _forge_lane.this_forge(fws)
    with pytest.raises(Failed, match="must carry owner"):
        _forge_lane.org_owner(fws)
    with pytest.raises(Failed, match="must carry kind and owner"):
        _forge_lane.org_forge(fws)

    (fws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[forge.identity.automation]\nsource = "app"\napp-id = 9\n\n'
        '[forge.identity.admin]\nsource = "token"\nsecret = "MY_ADM"\n\n'
        '[forge.identity.org]\nsource = "app"\napp-id = 10\n',
        encoding="utf-8",
    )
    sentinel_forge = cast("Any", SimpleNamespace(kind="github"))
    with monkeypatch.context() as m:
        for var in list(os.environ):
            if var.startswith(("FORGE_", "GITHUB_", "GH_", "MY_")):
                m.delenv(var, raising=False)
        m.setattr(
            _forge_lane,
            "connect_role_github_app",
            lambda _r, role, **_kw: (
                (sentinel_forge, "APP_KEY")
                if role in ("automation", "org")
                else (None, "")
            ),
        )
        assert _forge_lane.this_forge(fws) is sentinel_forge
        assert _forge_lane.org_owner(fws) == "acme"
        assert _forge_lane.org_forge(fws) == (sentinel_forge, "APP_KEY")

        m.setattr(_forge_lane, "connect_role_github_app", lambda *_a, **_kw: (None, ""))
        m.setattr(_forge_lane, "_connect", lambda *_a, **_kw: sentinel_forge)
        m.setattr(_forge_lane, "in_ci", lambda: True)
        with pytest.raises(Failed, match="missing admin credential"):
            _forge_lane.admin_forge(fws)
        with pytest.raises(Failed, match="missing org credential"):
            _forge_lane.org_forge(fws)

        m.setattr(_forge_lane, "in_ci", lambda: False)
        assert _forge_lane.admin_forge(fws) == (sentinel_forge, "")
        assert _forge_lane.org_forge(fws) == (sentinel_forge, "")
        m.setenv("MY_ADM", "adm-val")
        assert _forge_lane.admin_forge(fws) == (sentinel_forge, "MY_ADM")

    # 3. _words.explained with code step, words placeholders, and missing input skips.
    wws = tmp_path / "wws"
    wws.mkdir()
    (wws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python"]\n', encoding="utf-8"
    )
    _write_py_pkg(wws, "packages/a", "a")

    code_rec = _steps.StepRecord(
        step="code-check",
        phase="lint",
        run=lambda _c: None,
        fix=lambda _c: None,
        scope="workspace",
        provides=(("out_k", "file"),),
        reads=("missing_input_k",),
    )
    code_lines = "\n".join(_words.explained(code_rec, root=wws))
    assert "fix:" in code_lines
    assert "provides: out_k (file)" in code_lines
    assert "reads: missing_input_k" in code_lines
    assert "no provider for missing_input_k" in code_lines

    w_spec = _words.Words(
        judge=(
            "custom-cli",
            "--cache={cache}",
            "--py={python}",
            "--target={variant}",
            "{paths}",
            "{arguments}",
        ),
        fix=("custom-cli", "--fix"),
        env=(("CUSTOM_FLAG", "1"),),
        matrix=(("variant", ("a", "b")),),
    )
    words_rec = _steps.StepRecord(
        step="word-check",
        phase="lint",
        run=lambda _c: None,
        scope="package",
        extensions=("python",),
        words=w_spec,
        reads=("missing_pkg_input",),
    )
    word_lines = "\n".join(_words.explained(words_rec, root=wws))
    assert "matrix: variant = a, b" in word_lines
    assert "env: CUSTOM_FLAG=1" in word_lines
    assert "{cache}:" in word_lines
    assert "{python}:" in word_lines
    assert "{paths}:" in word_lines
    assert "{arguments}:" in word_lines
    assert "reads: missing_pkg_input" in word_lines
