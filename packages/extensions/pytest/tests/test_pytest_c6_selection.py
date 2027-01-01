"""Phase C6: per-package [tests] selection = "on" and scheduled escape audit."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery import git
from livery.extensions.pytest import _runner
from livery.git.testing import seeded
from livery.workshop._proved import ItemSelection
from livery.workshop_sdk import Package, RunContext

_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _desk_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _build_clone_workspace(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", "-q", "-b", "main")
    repo = base / "work"
    _git(base, "clone", "-q", str(bare), str(repo))
    (repo / "workshop.toml").write_text("[workspace]\n")
    (repo / "pytest.toml").write_text("[pytest]\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed")
    _git(repo, "push", "-q", "-u", "origin", "main")


def _clone_workspace(tmp_path: Path) -> Path:
    seeded(_build_clone_workspace, tmp_path)
    repo = tmp_path / "work"
    return repo


# --- Unit tests for _filter_selected_items and all-skipped paths -------------


def test_filter_selected_items_respects_mode_and_escapes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Selection skips proved items only for selection='on' non-escaped packages."""
    pkg_on = Package(
        tmp_path / "packages" / "on_pkg",
        "packages/on_pkg",
        "on-pkg",
        (),
        test_selection="on",
    )
    pkg_esc = Package(
        tmp_path / "packages" / "esc_pkg",
        "packages/esc_pkg",
        "esc-pkg",
        (),
        test_selection="on",
    )
    pkg_shadow = Package(
        tmp_path / "packages" / "sh_pkg",
        "packages/sh_pkg",
        "sh-pkg",
        (),
        test_selection="shadow",
    )
    items = (
        "packages/on_pkg/tests/test_a.py",
        "packages/on_pkg/tests/test_b.py",
        "packages/esc_pkg/tests/test_c1.py",
        "packages/esc_pkg/tests/test_c2.py",
        "packages/sh_pkg/tests/test_d.py",
    )
    sel = ItemSelection(
        selected=("packages/on_pkg/tests/test_b.py",),
        skipped=(
            "packages/on_pkg/tests/test_a.py",
            "packages/esc_pkg/tests/test_c1.py",
            "packages/esc_pkg/tests/test_c2.py",
            "packages/sh_pkg/tests/test_d.py",
        ),
        reasons={
            "packages/on_pkg/tests/test_a.py": "proved",
            "packages/on_pkg/tests/test_b.py": "packages/on_pkg/src/mod.py",
            "packages/esc_pkg/tests/test_c1.py": "proved",
            "packages/esc_pkg/tests/test_c2.py": "proved",
            "packages/sh_pkg/tests/test_d.py": "proved",
        },
    )
    to_run, skipped_live = _runner._filter_selected_items(
        items,
        packages=(pkg_on, pkg_esc, pkg_shadow),
        selection=sel,
        escaped_pkgs=frozenset({"packages/esc_pkg"}),
    )
    assert skipped_live == ("packages/on_pkg/tests/test_a.py",)
    assert to_run == (
        "packages/on_pkg/tests/test_b.py",
        "packages/esc_pkg/tests/test_c1.py",
        "packages/esc_pkg/tests/test_c2.py",
        "packages/sh_pkg/tests/test_d.py",
    )
    out = capsys.readouterr().out
    assert "proved (select): packages/on_pkg/tests/test_b.py" in out
    assert "packages/on_pkg/src/mod.py" in out
    assert out.count("packages/esc_pkg running whole due to recorded escape") == 1
    assert "skipping 1 proved item(s)" in out


def test_run_items_all_skipped_in_ci_records_measure_and_handles_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When all items skip under select=True, measures record (and warn on err)."""
    repo = _clone_workspace(tmp_path)
    pkg = repo / "packages" / "demo"
    (pkg / "tests").mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "acme-demo"\n[tests]\nselection = "on"\n'
    )
    item = "packages/demo/tests/test_a.py"
    (repo / item).write_text("def test_a(): assert True\n")
    sel = ItemSelection(selected=(), skipped=(item,), reasons={item: "proved"})
    run = RunContext(
        "github", "8101", "push", "refs/heads/main", leg="check-ubuntu-latest-3.14"
    )
    monkeypatch.setattr(
        "livery.workshop._proved.shadow_select_items",
        lambda *a, **kw: (sel, ""),
    )
    monkeypatch.setattr(
        "livery.workshop._proved.active_escaped_packages",
        lambda *a, **kw: (frozenset(), ""),
    )
    monkeypatch.setattr(_runner, "ci_run", lambda: run)
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: run)
    monkeypatch.setattr(
        "livery.workshop._proved.record_selection_measure",
        lambda *a, **kw: "",
    )

    assert _runner.run_items(repo, [item], shadow=True, select=True) == ()

    # Measure write error logs cleanly without failing.
    monkeypatch.setattr(
        "livery.workshop._proved.record_selection_measure",
        lambda *a, **kw: "measure err",
    )
    assert _runner.run_items(repo, [item], shadow=True, select=True) == ()
    assert "measures: measure err" in capsys.readouterr().out

    # Desk all-skipped (shadow=False) returns empty without touching CI measures.
    monkeypatch.setattr(_runner, "ci_run", lambda: None)
    assert _runner.run_items(repo, [item], shadow=False, select=True) == ()


# --- C6 Acceptance #2: one-line change selects only affected item & prints file


def test_selection_on_prints_selected_items_and_changed_file_on_one_line_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Editing one module runs only items that read it and prints the changed file."""
    for marker in ("CI", "GITHUB_ACTIONS", "GITEA_ACTIONS", "GITLAB_CI"):
        monkeypatch.delenv(marker, raising=False)
    repo = _clone_workspace(tmp_path)
    pkg = repo / "packages" / "forge"
    (pkg / "src" / "mini_forge").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "mini-forge"\n[tests]\nselection = "on"\n'
    )
    (pkg / "src" / "mini_forge" / "__init__.py").write_text("")
    types_mod = pkg / "src" / "mini_forge" / "_types.py"
    types_mod.write_text("VALUE = 1\n")
    item_types = "packages/forge/tests/test_types.py"
    item_other = "packages/forge/tests/test_other.py"
    (repo / item_types).write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(pkg / 'src')!r})\n"
        "from mini_forge import _types\n\n"
        "def test_value():\n"
        "    assert _types.VALUE >= 1\n"
    )
    (repo / item_other).write_text("def test_independent():\n    assert 2 + 2 == 4\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add mini_forge")

    store = _desk_store(repo)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    # First run records both items as proved green.
    started: list[str] = []
    out1 = _runner.run_items(
        repo,
        [item_types, item_other],
        max_workers=2,
        record=True,
        local=True,
        select=True,
        store=store,
        on_start=started.append,
    )
    assert len(out1) == 2 and all(o.verdict == "green" for o in out1)
    assert set(started) == {item_types, item_other}
    capsys.readouterr()

    # One-line change in _types.py: ONLY test_types.py runs, naming _types.py!
    types_mod.write_text("VALUE = 2\n")
    started.clear()
    out2 = _runner.run_items(
        repo,
        [item_types, item_other],
        max_workers=2,
        record=True,
        local=True,
        select=True,
        store=store,
        on_start=started.append,
    )
    out_text = capsys.readouterr().out
    assert started == [item_types]
    assert len(out2) == 1 and out2[0].verdict == "green"
    assert (
        "proved (select): packages/forge/tests/test_types.py"
        " (packages/forge/src/mini_forge/_types.py)" in out_text
    )
    assert "skipping 1 proved item(s)" in out_text


# --- C6 Acceptance #1: scheduled audit catches escape & reverts package whole


def test_scheduled_audit_catches_escape_names_unit_and_file_and_puts_pkg_whole(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An undeclared git-read escape turns nightly red and reverts pkg to whole runs."""
    repo = _clone_workspace(tmp_path)
    pkg = repo / "packages" / "demo"
    (pkg / "fixtures").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "acme-demo"\n[tests]\nselection = "on"\n'
    )
    (pkg / "fixtures" / "banner.txt").write_text("v1\n")
    item_git = "packages/demo/tests/test_git_escape.py"
    item_ok = "packages/demo/tests/test_ok.py"
    (repo / item_git).write_text(
        "import subprocess\n\n"
        "def test_banner():\n"
        "    out = subprocess.check_output(\n"
        '        ["git", "show", "HEAD:packages/demo/fixtures/banner.txt"],\n'
        f"        cwd={str(repo)!r},\n"
        "        text=True,\n"
        "    ).strip()\n"
        '    assert out == "v1"\n'
    )
    (repo / item_ok).write_text("def test_ok():\n    assert True\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed v1")
    sha1 = _git(repo, "rev-parse", "HEAD")

    store = _ci_store(repo)
    run1 = RunContext(
        "github",
        "8201",
        "push",
        "refs/heads/main",
        head_sha=sha1,
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    monkeypatch.setattr(_runner, "ci_run", lambda: run1)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: run1)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    # 1. Seed proved green rows on main for both items.
    failures1 = _runner.ci_item_runner(
        dirs=("packages/demo/tests",),
        root=repo,
        env=dict(os.environ),
        serial=True,
    )
    assert failures1 == []
    # Bundle the leg artifact and run gate's fold_run to flush spooled proved rows.
    from livery.workshop import _fold, _metrics

    monkeypatch.setattr("livery.workshop._fold.state_store", lambda root: store)
    _lines, put_why = _metrics.put_leg(
        repo,
        run1,
        job="check (ubuntu-latest, 3.14)",
        label=run1.leg,
        trace=repo / "none.json",
    )
    assert put_why == ""
    _fold.fold_run(repo, run1, folders={})
    # Clean scheduled audit on unchanged tree records zero escapes.
    clean_audit = _runner.run_items(
        repo,
        [item_git, item_ok],
        max_workers=2,
        audit=True,
        store=store,
    )
    assert all(o.verdict == "green" and not o.escaped for o in clean_audit)
    capsys.readouterr()

    # 2. Change banner.txt without [tests] reads -> scheduled audit catches it.
    (pkg / "fixtures" / "banner.txt").write_text("v2\n")
    _git(repo, "add", "packages/demo/fixtures/banner.txt")
    _git(repo, "commit", "-q", "-m", "bump banner to v2")
    sha2 = _git(repo, "rev-parse", "HEAD")

    nightly_run = RunContext(
        "github",
        "8202",
        "schedule",
        "refs/heads/main",
        head_sha=sha2,
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    monkeypatch.setattr(_runner, "ci_run", lambda: nightly_run)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: nightly_run)

    failures_audit = _runner.ci_item_runner(
        "-m",
        "not release or scheduled",
        dirs=("packages/demo/tests",),
        root=repo,
        env={**os.environ, "WORKSHOP_TRIGGER": "scheduled"},
        serial=True,
    )
    audit_out = capsys.readouterr().out
    assert len(failures_audit) == 1
    assert "ESCAPE: changed packages/demo/fixtures/banner.txt" in failures_audit[0]
    assert "ESCAPE: test.pytest@packages/demo/tests/test_git_escape.py" in audit_out
    assert "packages/demo/fixtures/banner.txt" in audit_out
    assert "putting packages/demo back to whole runs" in audit_out

    # 3. Next normal run executes ALL items of packages/demo (whole run fallback!).
    started: list[str] = []
    _runner.run_items(
        repo,
        [item_git, item_ok],
        max_workers=2,
        select=True,
        store=store,
        on_start=started.append,
    )
    fallback_out = capsys.readouterr().out
    assert "packages/demo running whole due to recorded escape" in fallback_out
    assert set(started) == {item_git, item_ok}

    # 4. Also cover record_escapes write-error warning path in audit mode.
    monkeypatch.setattr(
        "livery.workshop._proved.record_escapes",
        lambda *a, **kw: "escape write err",
    )
    monkeypatch.setattr(
        "livery.workshop._proved.shadow_select_items",
        lambda *a, **kw: (
            ItemSelection(
                selected=(), skipped=(item_git, item_ok), reasons={item_git: "proved"}
            ),
            "",
        ),
    )
    _runner.run_items(
        repo,
        [item_git, item_ok],
        max_workers=2,
        audit=True,
        store=store,
    )
    assert "proved (escapes): escape write err" in capsys.readouterr().out


def test_the_step_s_units_are_the_test_files_of_each_suite(tmp_path: Path) -> None:
    """The step's units are the test files pytest collects, by suite."""
    from livery.workshop._extensions import declaration
    from livery.workshop._sdk_host import discover_step_units_for_suites

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["pytest", "python"]\n'
    )
    pkg_dir = tmp_path / "packages" / "demo"
    (pkg_dir / "tests").mkdir(parents=True)
    (pkg_dir / "tests" / "test_one.py").write_text("def test_x(): pass\n")
    (pkg_dir / "tests" / "conftest.py").write_text("")
    pkg = Package(
        path="packages/demo",
        directory=pkg_dir,
        name="demo",
        depends=(),
        extensions=("python",),
    )
    found = declaration("pytest")
    assert found is not None
    step = next(rec for rec in found.additions.steps if rec.name == "test.pytest")
    assert discover_step_units_for_suites(tmp_path, step, (pkg,)) == {
        "packages/demo": ("packages/demo/tests/test_one.py",)
    }


def test_metered_run_writes_per_item_coverage_and_ran_items_and_respects_no_select(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Metered run_items isolates COVERAGE_FILE per item and logs ran items."""
    from livery.extensions.pytest import _coverage
    from livery.workshop._proved import NO_SELECT_VARIABLE, read_ran_items

    repo = _clone_workspace(tmp_path)
    (repo / "packages" / "demo" / "tests").mkdir(parents=True)
    (repo / "packages" / "demo" / "workshop.toml").write_text(
        'name = "demo"\n\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    item_a = "packages/demo/tests/test_a.py"
    item_b = "packages/demo/tests/test_b.py"
    (repo / item_a).write_text("def test_a():\n    assert 1 == 1\n", encoding="utf-8")
    (repo / item_b).write_text("def test_b():\n    assert 2 == 2\n", encoding="utf-8")
    (repo / ".coveragerc").write_text(
        "[run]\nparallel = true\nbranch = true\nrelative_files = true\n",
        encoding="utf-8",
    )
    stale_dir = _coverage.item_coverage_dir(repo, item_a)
    stale_dir.mkdir(parents=True, exist_ok=True)
    stale = (stale_dir / ".coverage.stale", stale_dir / "rust-1-2_0.profraw")
    for left in stale:
        left.write_text("old", encoding="utf-8")

    env = dict(os.environ)
    env[_coverage.METER] = str(repo / ".coveragerc")
    outcomes = _runner.run_items(
        repo,
        [item_a, item_b],
        env=env,
        max_workers=1,
        record=False,
    )
    assert [o.verdict for o in outcomes] == ["green", "green"]
    assert not any(left.exists() for left in stale)
    ran = read_ran_items(repo)
    assert set(ran.ran) == {item_a, item_b}
    assert all(len(fp) == 64 for fp in ran.ran.values())
    assert ran.narrowed is False

    # Also exercise the unmetered path explicitly even when the outer test runner
    # has COVERAGE_PROCESS_START set in os.environ.
    unmetered_env = {k: v for k, v in os.environ.items() if k != _coverage.METER}
    unmetered = _runner.run_items(
        repo, [item_a], env=unmetered_env, max_workers=1, record=False
    )
    assert [o.verdict for o in unmetered] == ["green"]

    # NO_SELECT_VARIABLE disables live selection inside ci_item_runner.
    seen_select: list[bool] = []

    def _fake_run_items(*args: object, **kwargs: object) -> tuple[object, ...]:
        del args
        seen_select.append(bool(kwargs["select"]))
        return ()

    monkeypatch.setattr(_runner, "run_items", _fake_run_items)
    monkeypatch.setenv(NO_SELECT_VARIABLE, "1")
    assert _runner.ci_item_runner(dirs=(item_a,), root=repo, env=dict(os.environ)) == []
    assert seen_select == [False]

    monkeypatch.delenv(NO_SELECT_VARIABLE, raising=False)
    from livery.workshop._proved import without_item_selection

    with without_item_selection():
        assert (
            _runner.ci_item_runner(dirs=(item_a,), root=repo, env=dict(os.environ))
            == []
        )
    assert seen_select == [False, False]


def test_root_workspace_tests_selection_on_and_escape_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Root [tests] selection = 'on' skips proved tests/ items and honours escapes."""
    from livery.workshop import workspace_suite
    from livery.workshop._proved import (
        active_escaped_packages,
        detect_item_escapes,
        record_escapes,
    )

    for marker in ("CI", "GITHUB_ACTIONS", "GITEA_ACTIONS", "GITLAB_CI"):
        monkeypatch.delenv(marker, raising=False)
    repo = _clone_workspace(tmp_path)
    (repo / "tests").mkdir()
    helper = repo / "tests" / "helper_data.txt"
    helper.write_text("v1\n", encoding="utf-8")
    item_reads = "tests/test_root_reads.py"
    item_other = "tests/test_root_other.py"
    (repo / item_reads).write_text(
        "from pathlib import Path\n\n"
        "def test_reads():\n"
        f"    assert Path({str(helper)!r}).read_text().strip() in ('v1', 'v2')\n",
        encoding="utf-8",
    )
    (repo / item_other).write_text(
        "def test_other():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add root tests")

    # Fallback first: without [tests] selection, root defaults to shadow.
    suite_shadow = workspace_suite(repo)
    assert suite_shadow is not None
    assert suite_shadow.path == "tests"
    assert suite_shadow.test_selection == "shadow"
    sel_all = ItemSelection(
        selected=(),
        skipped=(item_reads, item_other),
        reasons={item_reads: "proved", item_other: "proved"},
    )
    to_run_shadow, skipped_shadow = _runner._filter_selected_items(
        (item_reads, item_other),
        packages=(suite_shadow,),
        selection=sel_all,
        escaped_pkgs=frozenset(),
    )
    assert skipped_shadow == ()
    assert to_run_shadow == (item_reads, item_other)

    # With [tests] selection = "on", root workshop.toml selects changed items.
    (repo / "workshop.toml").write_text(
        '[workspace]\n\n[tests]\nselection = "on"\n', encoding="utf-8"
    )
    _git(repo, "add", "workshop.toml")
    _git(repo, "commit", "-q", "-m", "enable root selection")
    suite_on = workspace_suite(repo)
    assert suite_on is not None
    assert suite_on.test_selection == "on"

    store = _desk_store(repo)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)
    started: list[str] = []
    out1 = _runner.run_items(
        repo,
        [item_reads, item_other],
        max_workers=1,
        record=True,
        local=True,
        select=True,
        store=store,
        on_start=started.append,
    )
    assert len(out1) == 2 and all(o.verdict == "green" for o in out1)
    assert set(started) == {item_reads, item_other}
    capsys.readouterr()

    helper.write_text("v2\n", encoding="utf-8")
    started.clear()
    out2 = _runner.run_items(
        repo,
        [item_reads, item_other],
        max_workers=1,
        record=True,
        local=True,
        select=True,
        store=store,
        on_start=started.append,
    )
    assert started == [item_reads]
    assert len(out2) == 1 and out2[0].verdict == "green"
    assert "skipping 1 proved item(s)" in capsys.readouterr().out

    # Root escape pins against root workshop.toml and clears once it changes.
    run = RunContext(
        "github",
        "9101",
        "schedule",
        "refs/heads/main",
        head_sha=_git(repo, "rev-parse", "HEAD"),
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    ci_store = _ci_store(repo)
    escapes = detect_item_escapes(
        repo,
        step="test.pytest",
        selection=sel_all,
        red_items=(item_other,),
        packages=(suite_on,),
        run=run,
        store=ci_store,
    )
    assert len(escapes) == 1
    assert escapes[0].package == "tests"
    assert escapes[0].contract_digest
    assert record_escapes(repo, escapes, local=True, store=store) == ""
    active_before, why = active_escaped_packages(repo, store=store)
    assert why == ""
    assert "tests" in active_before

    to_run_esc, skipped_esc = _runner._filter_selected_items(
        (item_reads, item_other),
        packages=(suite_on,),
        selection=sel_all,
        escaped_pkgs=active_before,
    )
    assert skipped_esc == ()
    assert to_run_esc == (item_reads, item_other)

    # Updating root workshop.toml clears the root escape automatically.
    (repo / "workshop.toml").write_text(
        '[workspace]\n\n[tests]\nselection = "on"\nreads = ["tests/helper_data.txt"]\n',
        encoding="utf-8",
    )
    active_after, why2 = active_escaped_packages(repo, store=store)
    assert why2 == ""
    assert "tests" not in active_after
    suite_updated = workspace_suite(repo)
    assert suite_updated is not None
    assert suite_updated.test_reads == ("tests/helper_data.txt",)
