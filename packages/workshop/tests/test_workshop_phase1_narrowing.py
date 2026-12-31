"""Phase 1 narrowing, root attribution, uv.lock, module reach, and pages tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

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
