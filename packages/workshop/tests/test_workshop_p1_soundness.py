"""Phase P1 soundness tests: unit keys, path narrowing, enabled=false, and drift."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop import (
    _categories,
    _extensions,
    _proved,
    _shipped_files,
    _steps,
    _templates,
    _words,
)
from livery.workshop._footprint import file_digest
from livery.workshop._influence import Changes, InputEntry, Inputs, select
from livery.workshop._packages import discover_packages, workspace_suite
from livery.workshop._phases import PhaseContext, StepOutcome, walk_steps
from livery.workshop._steps import PATHS, StepRecord
from workshop_installed import skip_unless_installed

_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_git(root: Path) -> None:
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")


def _write_python_member(
    root: Path,
    name: str,
    *,
    depends: tuple[str, ...] = (),
    extra_contract: str = "",
) -> Path:
    pkg = root / "packages" / name
    (pkg / "src" / "acme" / name).mkdir(parents=True, exist_ok=True)
    (pkg / "tests").mkdir(parents=True, exist_ok=True)
    (pkg / "src" / "acme" / name / "__init__.py").write_text(
        f'"""Package {name}."""\n\nVALUE = 1\n', encoding="utf-8"
    )
    (pkg / "tests" / f"test_{name}.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    dep_lines = "".join(
        f'\n[[depends]]\npath = "{dep}"\nkind = "runtime"\nfloor = "0.1.0"\n'
        for dep in depends
    )
    (pkg / "workshop.toml").write_text(
        f'name = "acme-{name}"\n{dep_lines}\n{extra_contract}',
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        f'[project]\nname = "acme-{name}"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (pkg / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    (pkg / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    return pkg


def _mount_workspace(
    root: Path, monkeypatch: pytest.MonkeyPatch, extensions: list[str]
) -> None:
    from livery.footman import _registry as footman_registry

    listed = ", ".join(f'"{ext}"' for ext in extensions)
    if not (root / "workshop.toml").is_file():
        (root / "workshop.toml").write_text(
            f'[workspace]\nname = "acme"\nextensions = [{listed}]\n\n'
            '[forge]\nkind = "github"\nowner = "acme"\n',
            encoding="utf-8",
        )
    monkeypatch.setattr(_extensions, "workspace_root", lambda start=None: root)
    with footman_registry.capture():
        _extensions.mount_extensions(root)


# --- 1. README / CHANGELOG categories and pytest unit keys --------------------


def test_readme_and_changelog_categories_do_not_move_unrelated_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing README.md or CHANGELOG.md stays out of code and dependent unit keys."""
    skip_unless_installed("python", "pytest", "ruff")
    state = _steps.snapshot()
    try:
        _mount_workspace(tmp_path, monkeypatch, ["python", "pytest", "ruff"])
        base = _write_python_member(tmp_path, "base")
        _write_python_member(tmp_path, "app", depends=("packages/base",))
        (base / "src" / "acme" / "base" / "extension.toml").write_text(
            '[extension]\ndescription = "base"\napi-version = 1\n', encoding="utf-8"
        )
        _init_git(tmp_path)

        pkgs = discover_packages(tmp_path)
        by_path = {p.path: p for p in pkgs}
        assert _categories.category_of(by_path["packages/base"], "README.md").name == (
            "readme"
        )
        assert (
            _categories.category_of(by_path["packages/base"], "CHANGELOG.md").name
            == "prose"
        )

        ctx = PhaseContext(root=tmp_path, packages=pkgs)
        pytest_rec = _steps.step_for("test.pytest")
        ruff_rec = _steps.step_for("lint.ruff")

        fp_base_test_0 = _proved.step_fingerprint(pytest_rec, ctx, "packages/base")
        fp_app_test_0 = _proved.step_fingerprint(pytest_rec, ctx, "packages/app")
        fp_app_ruff_0 = _proved.step_fingerprint(ruff_rec, ctx, "packages/app")

        # Editing README.md and CHANGELOG.md moves neither base's nor app's code keys.
        (base / "README.md").write_text("# base updated\n", encoding="utf-8")
        (base / "CHANGELOG.md").write_text("# Changelog v2\n", encoding="utf-8")
        assert _proved.step_fingerprint(pytest_rec, ctx, "packages/base") == (
            fp_base_test_0
        )
        assert _proved.step_fingerprint(pytest_rec, ctx, "packages/app") == (
            fp_app_test_0
        )
        assert _proved.step_fingerprint(ruff_rec, ctx, "packages/app") == (
            fp_app_ruff_0
        )

        # Editing base's non-.py source (extension.toml) moves base's test.pytest key.
        (base / "src" / "acme" / "base" / "extension.toml").write_text(
            '[extension]\ndescription = "base v2"\napi-version = 1\n',
            encoding="utf-8",
        )
        fp_base_test_1 = _proved.step_fingerprint(pytest_rec, ctx, "packages/base")
        assert fp_base_test_1 != fp_base_test_0

        # Editing base's pyproject.toml moves base's test.pytest key.
        (base / "pyproject.toml").write_text(
            '[project]\nname = "acme-base"\nversion = "0.2.0"\n', encoding="utf-8"
        )
        fp_base_test_2 = _proved.step_fingerprint(pytest_rec, ctx, "packages/base")
        assert fp_base_test_2 != fp_base_test_1
    finally:
        _steps.restore(state)


# --- 2. Surgical toolroom.lock invalidation & provider dependency closures ----


def test_a_tool_no_crate_runs_leaves_a_whole_suites_key_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a suite split into items keys on the whole lock; a crate does not."""
    skip_unless_installed("python", "pytest", "rust", "nextest")
    state = _steps.snapshot()
    try:
        _mount_workspace(tmp_path, monkeypatch, ["python", "pytest", "rust", "nextest"])
        _write_python_member(tmp_path, "app")
        crate = tmp_path / "packages" / "crate"
        (crate / "src").mkdir(parents=True)
        (crate / "src" / "lib.rs").write_text("", encoding="utf-8")
        (crate / "Cargo.toml").write_text(
            '[package]\nname = "crate"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        (crate / "workshop.toml").write_text('name = "crate"\n', encoding="utf-8")
        lock = tmp_path / "toolroom.lock"
        pins = 'schema = 1\nhosts = []\n\n[tools.rust]\nversion = "1.100.0"\n'
        lock.write_text(pins, encoding="utf-8")
        _init_git(tmp_path)
        pkgs = discover_packages(tmp_path)

        def keys() -> tuple[str, str]:
            found = _proved.proved_unit_keys(
                tmp_path, pkgs, ("packages/crate", "packages/app")
            )
            return found["packages/crate"], found["packages/app"]

        crate_0, app_0 = keys()
        assert crate_0 and app_0
        lock.write_text(pins + '\n[tools.zig]\nversion = "0.17.1"\n', encoding="utf-8")
        crate_1, app_1 = keys()
        assert crate_1 == crate_0
        assert app_1 != app_0
        # A tool the step runs still moves the crate's key.
        lock.write_text(pins.replace("1.100.0", "1.100.1"), encoding="utf-8")
        assert keys()[0] != crate_0
        # Units that cannot be listed leave the key covering the lock.
        monkeypatch.setattr(
            "livery.workshop._sdk_host.discover_step_units_for_suites",
            lambda *_a, **_k: (_ for _ in ()).throw(OSError("unreadable")),
        )
        lock.write_text(pins, encoding="utf-8")
        assert keys()[0] != crate_0
    finally:
        _steps.restore(state)


def test_toolroom_lock_moves_astro_and_wakes_only_matching_pytest_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bumping node moves astro units and wakes pytest item selection surgically."""
    skip_unless_installed("astro", "python", "pytest", "ruff")
    state = _steps.snapshot()
    try:
        _mount_workspace(tmp_path, monkeypatch, ["astro", "python", "pytest", "ruff"])
        _write_python_member(tmp_path, "app")
        site = tmp_path / "packages" / "site"
        (site / "src" / "pages").mkdir(parents=True)
        (site / "src" / "pages" / "index.astro").write_text("<html/>\n")
        (site / "workshop.toml").write_text('name = "acme-site"\n', encoding="utf-8")
        (site / "package.json").write_text(
            '{"name": "acme-site", "version": "0.1.0",'
            ' "dependencies": {"astro": "^5.0.0"}}\n',
            encoding="utf-8",
        )
        (tmp_path / "toolroom.lock").write_text(
            "schema = 1\nhosts = []\n\n"
            '[tools.node]\nversion = "24.1.0"\n\n'
            '[tools.ruff]\nversion = "0.15.0"\n\n'
            '[tools.pytest]\nversion = "9.0.0"\n\n'
            '[tools.git]\nversion = "2.48.0"\n',
            encoding="utf-8",
        )
        _init_git(tmp_path)

        pkgs = discover_packages(tmp_path)
        ctx = PhaseContext(root=tmp_path, packages=pkgs)
        astro_build = _steps.step_for("build.astro")
        astro_tc = _steps.step_for("typecheck.astro")
        astro_links = _steps.step_for("lint.astro-links")
        ruff_lint = _steps.step_for("lint.ruff")
        pytest_rec = _steps.step_for("test.pytest")

        fp_build_0 = _proved.step_fingerprint(astro_build, ctx, "packages/site")
        fp_tc_0 = _proved.step_fingerprint(astro_tc, ctx, "packages/site")
        fp_links_0 = _proved.step_fingerprint(astro_links, ctx, "packages/site")
        fp_ruff_0 = _proved.step_fingerprint(ruff_lint, ctx, "packages/app")
        fp_pytest_0 = _proved.step_fingerprint(pytest_rec, ctx, "packages/app")

        # Provide a receipt mapping npm -> node (as toolroom writes on sync).
        from livery.toolroom import Env, ToolReceipt

        Env.for_project(tmp_path).write_receipts(
            {
                "node": ToolReceipt(
                    tool="node",
                    version="24.3.0",
                    host="linux-x64",
                    kind="download",
                    mode="path",
                    entry_points=("node", "npm"),
                )
            },
            host="linux-x64",
        )

        # Record three items on the v1 lock: node-spawning, pure-python, unrecorded.
        item_file = "packages/app/tests/test_app.py"
        item_digest = file_digest(tmp_path, item_file)
        rs_node = _proved.ItemReadSet(
            files={item_file: item_digest},
            native_tools=("npm",),
            native_tool_versions=_proved.native_tool_versions_for(tmp_path, ("npm",)),
        )
        rs_pure = _proved.ItemReadSet(
            files={item_file: item_digest},
            native_tools=("git",),
            native_tool_versions=_proved.native_tool_versions_for(tmp_path, ("git",)),
        )
        rs_unrec = _proved.ItemReadSet(
            files={item_file: item_digest},
            unrecorded=True,
            fallback_fingerprint=_proved.unrecorded_fallback_fingerprint(
                tmp_path, item_file, mode="closure", packages=pkgs
            ),
        )
        assert rs_node.native_tool_versions == {"npm": "24.1.0"}
        assert _proved.item_read_set_matches(rs_node, tmp_path) == (True, "")
        assert _proved.item_read_set_matches(rs_pure, tmp_path) == (True, "")
        assert _proved.item_read_set_matches(
            rs_unrec, tmp_path, item=item_file, packages=pkgs
        ) == (True, "")

        # Legacy row with native_tools=("node",) and empty native_tool_versions
        # refuses so it refreshes once with pinned versions.
        rs_legacy = _proved.ItemReadSet(
            files={item_file: item_digest},
            native_tools=("node",),
        )
        assert _proved.item_read_set_matches(rs_legacy, tmp_path) == (
            False,
            "tool:node",
        )

        # Bump node in toolroom.lock.
        (tmp_path / "toolroom.lock").write_text(
            "schema = 1\nhosts = []\n\n"
            '[tools.node]\nversion = "24.2.0"\n\n'
            '[tools.ruff]\nversion = "0.15.0"\n\n'
            '[tools.pytest]\nversion = "9.0.0"\n\n'
            '[tools.git]\nversion = "2.48.0"\n',
            encoding="utf-8",
        )
        assert _proved.step_fingerprint(astro_build, ctx, "packages/site") != fp_build_0
        assert _proved.step_fingerprint(astro_tc, ctx, "packages/site") != fp_tc_0
        assert _proved.step_fingerprint(astro_links, ctx, "packages/site") != fp_links_0
        assert _proved.step_fingerprint(ruff_lint, ctx, "packages/app") == fp_ruff_0
        assert _proved.step_fingerprint(pytest_rec, ctx, "packages/app") != fp_pytest_0

        # Item-level selection: node and unrecorded items re-run; git stays proved.
        assert _proved.item_read_set_matches(rs_node, tmp_path) == (False, "tool:npm")
        assert _proved.item_read_set_matches(rs_pure, tmp_path) == (True, "")
        ok_unrec, reason_unrec = _proved.item_read_set_matches(
            rs_unrec, tmp_path, item=item_file, packages=pkgs
        )
        assert ok_unrec is False and "changed" in reason_unrec
    finally:
        _steps.restore(state)


def test_provider_dependency_closure_and_record_extensions_move_test_pytest_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing a provider's runtime dep or a record.extensions provider moves keys."""
    skip_unless_installed("python", "pytest")
    state = _steps.snapshot()
    try:
        _mount_workspace(tmp_path, monkeypatch, ["python", "pytest"])
        shared = _write_python_member(tmp_path, "shared")
        ext_py = _write_python_member(
            tmp_path, "ext-python", depends=("packages/shared",)
        )
        ext_pytest = _write_python_member(
            tmp_path, "ext-pytest", depends=("packages/shared",)
        )
        _write_python_member(tmp_path, "app")
        _init_git(tmp_path)

        pkgs = discover_packages(tmp_path)
        ctx = PhaseContext(root=tmp_path, packages=pkgs)
        pytest_rec = _steps.step_for("test.pytest")

        def _fake_provider(self: _proved.FingerprintContext, ext: str) -> str:
            if ext == "pytest":
                return "packages/ext-pytest"
            if ext == "python":
                return "packages/ext-python"
            return ""

        monkeypatch.setattr(
            _proved.FingerprintContext, "extension_provider", _fake_provider
        )
        fp0 = _proved.step_fingerprint(pytest_rec, ctx, "packages/app")

        # Editing packages/ext-python/src/... (a record.extensions provider) moves key.
        (ext_py / "src" / "acme" / "ext-python" / "_backend.py").write_text(
            "BACKEND = 2\n", encoding="utf-8"
        )
        fp1 = _proved.step_fingerprint(pytest_rec, ctx, "packages/app")
        assert fp1 != fp0

        # Editing packages/shared/src/... (provider runtime dep) moves key.
        (shared / "src" / "acme" / "shared" / "__init__.py").write_text(
            "VALUE = 2\n", encoding="utf-8"
        )
        fp2 = _proved.step_fingerprint(pytest_rec, ctx, "packages/app")
        assert fp2 != fp1

        # Editing provider's own src also moves key.
        (ext_pytest / "src" / "acme" / "ext-pytest" / "__init__.py").write_text(
            "VALUE = 2\n", encoding="utf-8"
        )
        assert _proved.step_fingerprint(pytest_rec, ctx, "packages/app") != fp2
    finally:
        _steps.restore(state)


# --- 3. Narrowing, tasks.py/conftest.py, enabled=false, and skipped verdicts --


def test_narrowed_paths_cover_examples_scripts_root_tasks_and_rumdl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Narrowed steps pass non-src/tests files plus root tasks.py and conftest.py."""
    skip_unless_installed("python", "ruff", "mypy", "basedpyright", "rumdl")
    state = _steps.snapshot()
    try:
        _mount_workspace(
            tmp_path, monkeypatch, ["python", "ruff", "mypy", "basedpyright", "rumdl"]
        )
        foo = _write_python_member(tmp_path, "foo")
        _write_python_member(tmp_path, "bar")
        (foo / "docs" / "examples").mkdir(parents=True)
        (foo / "docs" / "examples" / "demo.py").write_text("x = 1\n")
        (foo / "docs" / "index.md").write_text("# Foo\n")
        (foo / "scripts").mkdir()
        (foo / "scripts" / "tool.py").write_text("y = 2\n")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_root.py").write_text("def test_r(): pass\n")
        (tmp_path / "tasks.py").write_text("X = 1\n")
        (tmp_path / "conftest.py").write_text("Y = 1\n")
        (tmp_path / "README.md").write_text("# Root\n")
        _init_git(tmp_path)

        pkgs = discover_packages(tmp_path)
        by_path = {p.path: p for p in pkgs}
        suite = workspace_suite(tmp_path)
        assert suite is not None

        # Narrowed lint.ruff on foo includes docs/examples/demo.py and scripts/tool.py.
        ctx_foo = PhaseContext(
            root=tmp_path, packages=pkgs, subset=(by_path["packages/foo"],)
        )
        ruff_foo = _steps.scoped_paths(ctx_foo, "lint.ruff")
        assert "packages/foo/src" in ruff_foo
        assert "packages/foo/tests" in ruff_foo
        assert "packages/foo/docs/examples/demo.py" in ruff_foo
        assert "packages/foo/scripts/tool.py" in ruff_foo
        assert "packages/bar/src" not in ruff_foo

        # Narrowed lint.rumdl on foo includes CHANGELOG.md, README.md, docs/index.md.
        rumdl_foo = _steps.scoped_paths(ctx_foo, "lint.rumdl")
        assert rumdl_foo == (
            "packages/foo/CHANGELOG.md",
            "packages/foo/README.md",
            "packages/foo/docs/index.md",
        )

        # Narrowed tests unit includes root tasks.py and conftest.py for ruff,
        # and tasks.py (not conftest.py) for mypy / basedpyright.
        ctx_suite = PhaseContext(root=tmp_path, packages=pkgs, subset=(suite,))
        ruff_suite = _steps.scoped_paths(ctx_suite, "lint.ruff")
        assert "tests" in ruff_suite
        assert "tasks.py" in ruff_suite
        assert "conftest.py" in ruff_suite

        mypy_suite = _steps.scoped_paths(ctx_suite, "typecheck.mypy")
        assert mypy_suite == ("tests", "tasks.py")
        bp_suite = _steps.scoped_paths(ctx_suite, "typecheck.basedpyright")
        assert bp_suite == ("tests", "tasks.py")

        # Editing tasks.py moves typecheck.mypy@tests, typecheck.basedpyright@tests,
        # lint.ruff@tests, and format.ruff@tests fingerprints.
        ctx_all = PhaseContext(root=tmp_path, packages=pkgs)
        fps_before = {
            name: _proved.step_fingerprint(_steps.step_for(name), ctx_all, "tests")
            for name in (
                "typecheck.mypy",
                "typecheck.basedpyright",
                "lint.ruff",
                "format.ruff",
            )
        }
        (tmp_path / "tasks.py").write_text("X = 2\n")
        for name, before in fps_before.items():
            assert (
                _proved.step_fingerprint(_steps.step_for(name), ctx_all, "tests")
                != before
            ), name
    finally:
        _steps.restore(state)


def test_enabled_false_preserves_tests_never_falls_back_to_whole_and_records_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """enabled=false preserves tests/, runs nothing when all off, never marks green."""
    skip_unless_installed("python", "ruff")
    state = _steps.snapshot()
    try:
        _mount_workspace(tmp_path, monkeypatch, ["python", "ruff"])
        foo = _write_python_member(tmp_path, "foo")
        _write_python_member(
            tmp_path, "bar", extra_contract="[phases.lint.ruff]\nenabled = false\n"
        )
        (foo / "scripts").mkdir()
        (foo / "scripts" / "tool.py").write_text("x = 1\n")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_root.py").write_text("def test_r(): pass\n")
        (tmp_path / "tasks.py").write_text("X = 1\n")
        _init_git(tmp_path)

        # Case 1: one package off preserves enabled files, tests/, and tasks.py.
        pkgs = discover_packages(tmp_path)
        ctx = PhaseContext(root=tmp_path, packages=pkgs)
        paths = _steps.scoped_paths(ctx, "lint.ruff")
        assert paths != _steps.WHOLE
        assert "packages/foo/src" in paths
        assert "packages/foo/scripts/tool.py" in paths
        assert "tests" in paths
        assert "tasks.py" in paths
        assert all("packages/bar" not in p for p in paths)
        assert (
            "lint.ruff: packages/bar skips (turned off in packages/bar/workshop.toml)"
            in capsys.readouterr().out
        )

        # Case 2: root workshop.toml turns lint.ruff off -> prints workshop.toml,
        # scoped_paths returns () (never WHOLE), and walk records skipped (never green).
        (tmp_path / "workshop.toml").write_text(
            '[workspace]\nname = "acme"\nextensions = ["python", "ruff"]\n\n'
            '[forge]\nkind = "github"\nowner = "acme"\n\n'
            "[phases.lint.ruff]\nenabled = false\n",
            encoding="utf-8",
        )
        pkgs2 = discover_packages(tmp_path)
        ctx2 = PhaseContext(root=tmp_path, packages=pkgs2)
        assert _steps.scoped_paths(ctx2, "lint.ruff") == ()
        out = capsys.readouterr().out
        assert "lint.ruff: packages/foo skips (turned off in workshop.toml)" in out
        assert (
            "lint.ruff: packages/bar skips (turned off in packages/bar/workshop.toml)"
            in out
        )

        # Running a words step whose scoped_paths returns () invokes no tool
        # and records verdict="skipped" (never "green").
        called: list[tuple[str, ...]] = []
        monkeypatch.setattr(
            _words, "run_tool", lambda *a, **kw: called.append(tuple(map(str, a)))
        )
        words = _words.Words(("fake-tool", "{paths}"))
        empty_rec = StepRecord(
            "empty",
            "lint",
            _words.Command(words, "lint.empty"),
            narrowing=PATHS,
            tools=("fake-tool",),
            words=words,
            inputs=Inputs(reads=(InputEntry(category="prose", suffixes=(".rst",)),)),
        )
        _steps.register_step(empty_rec)
        outcomes: list[StepOutcome] = []
        walk_steps(
            PhaseContext(root=tmp_path, packages=pkgs2, subset=(pkgs2[0],)),
            (empty_rec,),
            outcomes=outcomes,
        )
        assert called == []
        assert outcomes == [StepOutcome(empty_rec, ".", "skipped")]
    finally:
        _steps.restore(state)


# --- 4. drift.check widening and unfiltered reporting -------------------------


def test_drift_check_widens_on_requires_python_and_first_tests_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing requires-python or adding first tests widens and fails drift.check."""
    skip_unless_installed("python", "ruff", "mypy", "pytest")
    state = _steps.snapshot()
    try:
        _mount_workspace(tmp_path, monkeypatch, ["python", "ruff", "mypy", "pytest"])
        foo = _write_python_member(tmp_path, "foo")
        _shipped_files.deliver(tmp_path)
        # Remove every file in foo/tests after initial birth so python_dirs omits it.
        for f in list((foo / "tests").rglob("*")):
            if f.is_file():
                f.unlink()
        (foo / "tests").rmdir()
        _shipped_files.deliver(tmp_path)
        _templates.apply_generated(tmp_path)
        _init_git(tmp_path)
        before_sha = _git(tmp_path, "rev-parse", "HEAD")

        monkeypatch.setattr(_templates, "_root", lambda: tmp_path)
        _templates.drift_check()

        drift_rec = _steps.step_for("drift.check")
        assert drift_rec.inputs is not None
        pkgs = discover_packages(tmp_path)
        ctx = PhaseContext(root=tmp_path, packages=pkgs)
        fp_before = _proved.step_fingerprint(drift_rec, ctx, ".")

        # 1. Editing requires-python in pyproject.toml widens drift.check and fails
        # on stale mypy.ini and ruff.toml even when files={"pyproject.toml"} is passed.
        pyproject_text = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
        (tmp_path / "pyproject.toml").write_text(
            pyproject_text.replace('">=3.11"', '">=3.13"'), encoding="utf-8"
        )
        sel_floor = select(
            drift_rec.inputs,
            Changes(tmp_path, ("pyproject.toml",), before=before_sha),
        )
        assert sel_floor.whole is True
        with pytest.raises(Failed) as caught_floor:
            _templates.drift_check(files=frozenset({"pyproject.toml"}))
        assert "mypy.ini" in str(caught_floor.value)
        assert "ruff.toml" in str(caught_floor.value)

        # Restore pyproject.toml so tree is clean again.
        (tmp_path / "pyproject.toml").write_text(pyproject_text, encoding="utf-8")
        _templates.drift_check()

        # 2. Adding the first file in root tests/ widens drift.check, moves its
        # fingerprint, and fails drift.check for stale mypy.ini/pytest.toml/ruff.toml.
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_root.py").write_text("def test_r(): pass\n")
        sel_root_tests = select(
            drift_rec.inputs,
            Changes(tmp_path, ("tests/test_root.py",), before=before_sha),
        )
        assert sel_root_tests.whole is True
        assert _proved.step_fingerprint(drift_rec, ctx, ".") != fp_before
        with pytest.raises(Failed) as caught_tests:
            _templates.drift_check(files=frozenset({"tests/test_root.py"}))
        assert "mypy.ini" in str(caught_tests.value)
        assert "pytest.toml" in str(caught_tests.value)
        assert "ruff.toml" in str(caught_tests.value)

        # 3. Adding the first test file in packages/foo/tests/ also widens drift.check.
        (tmp_path / "tests" / "test_root.py").unlink()
        (tmp_path / "tests").rmdir()
        _templates.drift_check()
        (foo / "tests").mkdir(exist_ok=True)
        (foo / "tests" / "test_foo.py").write_text("def test_f(): pass\n")
        sel_pkg_tests = select(
            drift_rec.inputs,
            Changes(tmp_path, ("packages/foo/tests/test_foo.py",), before=before_sha),
        )
        assert sel_pkg_tests.whole is True
        assert _proved.step_fingerprint(drift_rec, ctx, ".") != fp_before
        with pytest.raises(Failed) as caught_pkg:
            _templates.drift_check()
        assert "mypy.ini" in str(caught_pkg.value)
    finally:
        _steps.restore(state)


def test_p1_edge_paths_receipt_bin_dirs_nongit_narrowing_and_words_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover receipt bin-dir aliases, non-git scoped_paths, and words skip paths."""
    # 1. _receipt_tool_aliases handles paths dirs, .exe suffixes, and corrupt state.
    from livery.toolroom import Env, ToolReceipt

    tool_bin = tmp_path / "store" / "bin"
    tool_bin.mkdir(parents=True)
    (tool_bin / "npx.cmd").write_text("", encoding="utf-8")
    (tool_bin / "corepack.exe").write_text("", encoding="utf-8")
    env = Env.for_project(tmp_path)
    env.state_path.parent.mkdir(parents=True, exist_ok=True)
    env.state_path.write_bytes(b"\xff\xff\xff")
    assert _proved._receipt_tool_aliases(tmp_path) == {}
    env.write_receipts(
        {
            "empty": ToolReceipt(
                tool="",
                version="1.0.0",
                host="linux-x64",
                kind="download",
                mode="path",
            ),
            "node": ToolReceipt(
                tool="node",
                version="24.3.0",
                host="linux-x64",
                kind="download",
                mode="path",
                paths=(str(tool_bin), str(tmp_path / "missing-bin")),
            ),
        },
        host="linux-x64",
    )
    (tmp_path / "toolroom.lock").write_text(
        'schema = 1\nhosts = []\n\n[tools.node]\nversion = "24.3.0"\n',
        encoding="utf-8",
    )
    versions = _proved.native_tool_versions_for(
        tmp_path, ("npx.cmd", "corepack.exe", "unknown-bin")
    )
    assert versions == {"corepack.exe": "24.3.0", "npx.cmd": "24.3.0"}
    assert _proved.native_tool_versions_for(tmp_path, ()) == {}

    # 2. Non-git workspace scoped_paths walks disk and skips __pycache__ / .pyc.
    ws = tmp_path / "nongit"
    ws.mkdir()
    skip_unless_installed("python", "ruff", "mypy")
    state = _steps.snapshot()
    try:
        _mount_workspace(ws, monkeypatch, ["python", "ruff", "mypy"])
        foo = _write_python_member(ws, "foo")
        (foo / "__pycache__").mkdir()
        (foo / "__pycache__" / "x.pyc").write_bytes(b"0")
        (ws / "__pycache__").mkdir()
        (ws / "__pycache__" / "r.pyc").write_bytes(b"0")
        (ws / "tasks.py").write_text("X = 1\n", encoding="utf-8")
        (ws / "tests").mkdir()
        (ws / "tests" / "test_r.py").write_text("def test_r(): pass\n")
        pkgs = discover_packages(ws)
        suite = workspace_suite(ws)
        assert suite is not None
        # Root check-tests = false on mypy still fingerprints and passes tasks.py.
        (ws / "workshop.toml").write_text(
            '[workspace]\nname = "acme"\nextensions = ["python", "ruff", "mypy"]\n\n'
            '[forge]\nkind = "github"\nowner = "acme"\n\n'
            "[phases.typecheck.mypy]\ncheck-tests = false\n",
            encoding="utf-8",
        )
        ctx_suite = PhaseContext(root=ws, packages=pkgs, subset=(suite,))
        assert _steps.scoped_paths(ctx_suite, "typecheck.mypy") == ("tasks.py",)
        ctx_foo = PhaseContext(root=ws, packages=pkgs, subset=(pkgs[0],))
        assert "packages/foo/src" in _steps.scoped_paths(ctx_foo, "lint.ruff")
        mypy_rec = _steps.step_for("typecheck.mypy")
        fp_tasks_0 = _proved.step_fingerprint(mypy_rec, ctx_suite, "tests")
        (ws / "tasks.py").write_text("X = 2\n", encoding="utf-8")
        assert _proved.step_fingerprint(mypy_rec, ctx_suite, "tests") != fp_tasks_0

        # Words step with PACKAGE scope (0 files), PACKAGES narrowing (0 packages),
        # and NONE narrowing with missing compile-commands all record skipped.
        _init_git(ws)
        called: list[object] = []
        monkeypatch.setattr(_words, "run_tool", lambda *a, **kw: called.append(a))
        w_pkg = _words.Words(("fake-tool", "{paths}"))
        rec_pkg = StepRecord(
            "pkg-empty",
            "lint",
            _words.Command(w_pkg, "lint.pkg-empty"),
            scope=_steps.PACKAGE,
            extensions=("python",),
            tools=("fake-tool",),
            words=w_pkg,
            inputs=Inputs(reads=(InputEntry(category="prose", suffixes=(".rst",)),)),
        )
        w_pkgs = _words.Words(("fake-tool",))
        rec_pkgs = StepRecord(
            "pkgs-empty",
            "lint",
            _words.Command(w_pkgs, "lint.pkgs-empty"),
            narrowing=_steps.PACKAGES,
            extensions=("nonexistent-ext",),
            tools=("fake-tool",),
            words=w_pkgs,
        )
        w_none = _words.Words(("fake-tool", "-p", "{compile-commands}"))
        rec_none = StepRecord(
            "none-db",
            "lint",
            _words.Command(w_none, "lint.none-db"),
            scope=_steps.PACKAGE,
            extensions=("python",),
            tools=("fake-tool",),
            words=w_none,
            inputs=Inputs(reads=(InputEntry(category="source", suffixes=(".py",)),)),
        )
        for rec in (rec_pkg, rec_pkgs, rec_none):
            _steps.register_step(rec)
        outcomes: list[StepOutcome] = []
        walk_steps(
            PhaseContext(root=ws, packages=pkgs),
            (rec_pkg, rec_pkgs, rec_none),
            outcomes=outcomes,
        )
        assert called == []
        assert all(o.verdict == "skipped" for o in outcomes)
    finally:
        _steps.restore(state)


def test_ci_false_leaves_a_step_out_of_ci_runs_and_keeps_it_at_a_desk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ci = false`` drops the step from a CI gate and plan, never from a desk."""
    from livery.workshop import _ci_context, _plan

    skip_unless_installed("python", "ruff")
    state = _steps.snapshot()
    try:
        _mount_workspace(tmp_path, monkeypatch, ["python", "ruff"])
        _write_python_member(tmp_path, "foo")
        _init_git(tmp_path)
        contract = tmp_path / "workshop.toml"
        listed = contract.read_text(encoding="utf-8")
        ctx = PhaseContext(root=tmp_path, packages=discover_packages(tmp_path))
        run = _ci_context.RunContext(
            forge="github", event="pull_request", run_id="1", ref="refs/pull/1/merge"
        )

        # A step the contract does not name runs in both places.
        monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: run)
        assert "lint.ruff" in _steps.judges(ctx)
        assert _steps.kept_out_of_ci(ctx) == ()

        contract.write_text(
            f"{listed}\n[phases.lint.ruff]\nci = false\n", encoding="utf-8"
        )
        assert _steps.kept_out_of_ci(ctx) == ("lint.ruff",)
        assert "lint.ruff" not in _steps.judges(ctx)
        assert "format.ruff" in _steps.judges(ctx)
        monkeypatch.setattr(_ci_context, "run_context", lambda environ=None: None)
        assert _steps.kept_out_of_ci(ctx) == ()
        assert "lint.ruff" in _steps.judges(ctx)
        # The plan describes CI wherever it is computed.
        planned = {r.name for r in _plan._active_gated_steps(tmp_path)}
        assert "lint.ruff" not in planned
        assert "format.ruff" in planned

        # The step's own table wins over its phase's.
        contract.write_text(
            f"{listed}\n[phases.lint]\nci = false\n\n[phases.lint.ruff]\nci = true\n",
            encoding="utf-8",
        )
        assert not _steps.off_in_ci(_steps.step_for("lint.ruff"), tmp_path)
    finally:
        _steps.restore(state)


def test_ci_is_refused_in_a_package_contract_and_of_the_wrong_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the root contract keeps a step out of CI, with a boolean."""
    skip_unless_installed("python", "ruff")
    state = _steps.snapshot()
    try:
        _mount_workspace(tmp_path, monkeypatch, ["python", "ruff"])
        _write_python_member(
            tmp_path, "foo", extra_contract="[phases.lint.ruff]\nci = false\n"
        )
        contract = tmp_path / "workshop.toml"
        contract.write_text(
            f"{contract.read_text(encoding='utf-8')}\n"
            '[phases.format.ruff]\nci = "never"\n',
            encoding="utf-8",
        )
        found = _steps.option_problems(discover_packages(tmp_path), root=tmp_path)
        assert any(
            "packages/foo/workshop.toml" in line and "sets 'ci'" in line
            for line in found
        )
        assert any(
            line == "workshop.toml: [phases.format.ruff] ci is bool, not 'never'"
            for line in found
        )
    finally:
        _steps.restore(state)
