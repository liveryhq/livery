"""Proved-record gate decisions (Phase B4): refusals first, then desk & CI flows."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.git.testing import seeded
from livery.workshop import _proved, _quality, _scope, _steps
from livery.workshop._ci_context import RunContext
from livery.workshop._footprint import file_digest
from livery.workshop._packages import discover_packages
from livery.workshop._phases import PhaseContext
from livery.workshop._steps import PACKAGE, WORKSPACE, StepRecord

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


def _build_workspace(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")
    clone = base / "work"
    _git(base, "clone", "-q", str(bare), str(clone))
    (clone / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    (clone / "pyproject.toml").write_text('[project]\nname = "demo"\n')

    for name, deps in (
        ("base", ()),
        ("consumer", ("packages/base",)),
        ("alone", ()),
    ):
        pkg = clone / "packages" / name
        (pkg / "src" / name).mkdir(parents=True)
        (pkg / "tests").mkdir(parents=True)
        (pkg / "src" / name / "mod.py").write_text(f"{name} = 1\n")
        (pkg / "tests" / f"test_{name}.py").write_text("def test_ok(): assert True\n")
        (pkg / "pyproject.toml").write_text(f'[project]\nname = "acme-{name}"\n')
        dep_lines = "".join(
            f'\n[[depends]]\npath = "{dep}"\nkind = "runtime"\nfloor = "0.1.0"\n'
            for dep in deps
        )
        (pkg / "workshop.toml").write_text(
            f'name = "acme-{name}"\n'
            '[categories]\nsource = ["src/**"]\ntest = ["tests/**"]\n'
            f"{dep_lines}"
        )

    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "seed workspace")
    _git(clone, "push", "-q", "-u", "origin", "main")


def _make_workspace(tmp_path: Path) -> tuple[Path, Path]:
    """Bare origin + clone with three packages: base, consumer(->base), alone."""
    seeded(_build_workspace, tmp_path)
    bare = tmp_path / "origin.git"
    clone = tmp_path / "work"
    return bare, clone


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _desk_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _plat(
    os_name: str = "ubuntu-latest",
    image: str = "ubuntu24:20261203.1",
    py: str = "3.14.6",
) -> _proved.Platform:
    return _proved.Platform(os=os_name, image=image, python=py)


# --- Refusals and soundness invariants first ---------------------------------


def test_upstream_dependency_source_change_invalidates_consumer_fingerprint_only(
    tmp_path: Path,
) -> None:
    """Upstream dep source invalidates consumer; dep tests & prose do not."""
    _, clone = _make_workspace(tmp_path)
    packages = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=packages)
    step = StepRecord("fake", "test", lambda c: None, scope=PACKAGE)

    def _fps() -> dict[str, str]:
        cache = _proved.FingerprintContext.for_root(clone, packages)
        return {
            p.path: _proved.step_fingerprint(step, ctx, p.path, cache=cache)
            for p in packages
        }

    before = _fps()

    # 1. Editing prose under notes/ changes no package fingerprint.
    (clone / "notes").mkdir()
    (clone / "notes" / "plan.md").write_text("# plan\n")
    assert _fps() == before

    # 2. Editing upstream base's test file changes base alone, not consumer/alone.
    (clone / "packages" / "base" / "tests" / "test_base.py").write_text(
        "def test_ok(): assert 1 == 1\n"
    )
    after_dep_test = _fps()
    assert after_dep_test["packages/base"] != before["packages/base"]
    assert after_dep_test["packages/consumer"] == before["packages/consumer"]
    assert after_dep_test["packages/alone"] == before["packages/alone"]

    # 3. Editing upstream base's source changes base AND consumer, not alone.
    (clone / "packages" / "base" / "src" / "base" / "mod.py").write_text("base = 2\n")
    after_dep_src = _fps()
    assert after_dep_src["packages/base"] != after_dep_test["packages/base"]
    assert after_dep_src["packages/consumer"] != after_dep_test["packages/consumer"]
    assert after_dep_src["packages/alone"] == after_dep_test["packages/alone"]

    # 4. Editing root pyproject.toml invalidates all packages.
    (clone / "pyproject.toml").write_text('[project]\nname = "demo-v2"\n')
    after_root = _fps()
    for p in packages:
        assert after_root[p.path] != after_dep_src[p.path]


def test_main_refuses_branch_row_when_main_is_red_or_platform_differs(
    tmp_path: Path,
) -> None:
    """Flaky cross-ref (red on main + green on branch) and wrong image refuse."""
    _, clone = _make_workspace(tmp_path)
    packages = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=packages)
    step = StepRecord("fake", "lint", lambda c: None, scope=PACKAGE)
    fp = _proved.step_fingerprint(step, ctx, "packages/base")
    plat = _plat()
    other_image = _plat(image="ubuntu24:20261202.1")

    main_red = _proved.UnitRow(
        unit="lint.fake@packages/base",
        step="lint.fake",
        target="packages/base",
        platform=plat,
        entries=(
            _proved.ReadSetEntry(
                fingerprint=fp,
                verdict=_proved.RED,
                counts={"green": 0, "red": 1, "skipped": 0, "unfinished": 0},
                run="1001",
                when="2026-12-03T10:00:00+00:00",
                platform=plat,
            ),
        ),
    )
    branch_green = _proved.UnitRow(
        unit="lint.fake@packages/base",
        step="lint.fake",
        target="packages/base",
        platform=plat,
        entries=(
            _proved.ReadSetEntry(
                fingerprint=fp,
                verdict=_proved.GREEN,
                counts={"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
                run="1002",
                branch="feat/x",
                when="2026-12-03T11:00:00+00:00",
                platform=plat,
            ),
        ),
    )
    decision_flaky = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/base")],
        primary_rows={"lint.fake@packages/base": [main_red]},
        branch_rows={"lint.fake@packages/base": [("feat-x", branch_green)]},
        platform=plat,
        exact_image=True,
    )
    assert decision_flaky.proved == frozenset()
    assert decision_flaky.copied == ()
    assert decision_flaky.running == ((step, "packages/base", "flaky"),)

    branch_other_image = _proved.UnitRow(
        unit="lint.fake@packages/base",
        step="lint.fake",
        target="packages/base",
        platform=other_image,
        entries=(
            _proved.ReadSetEntry(
                fingerprint=fp,
                verdict=_proved.GREEN,
                counts={"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
                run="1003",
                branch="feat/y",
                when="2026-12-03T11:00:00+00:00",
                platform=other_image,
            ),
        ),
    )
    decision_img = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/base")],
        primary_rows={},
        branch_rows={"lint.fake@packages/base": [("feat-y", branch_other_image)]},
        platform=plat,
        exact_image=True,
    )
    assert decision_img.proved == frozenset()
    assert decision_img.copied == ()
    assert decision_img.running == ((step, "packages/base", "platform differs"),)


# --- Acceptance: desk flow, narrowing, revert, and CI main copy --------------


def _install_fake_steps(
    monkeypatch: pytest.MonkeyPatch,
    executed: list[tuple[str, str]],
) -> tuple[StepRecord, StepRecord, StepRecord]:
    """Register fake lint (package), test (workspace-ext), and workspace steps."""

    def _run_lint(ctx: PhaseContext) -> None:
        assert ctx.package is not None
        executed.append(("lint.fake", ctx.package.path))

    def _run_test(ctx: PhaseContext) -> None:
        for pkg in ctx.judged:
            executed.append(("test.fake", pkg.path))

    def _run_ws(ctx: PhaseContext) -> None:
        executed.append(("drift.fake", "."))

    s_lint = StepRecord("fake", "lint", _run_lint, scope=PACKAGE)
    s_test = StepRecord(
        "fake",
        "test",
        _run_test,
        scope=WORKSPACE,
        extensions=("python",),
    )
    s_ws = StepRecord("fake", "drift", _run_ws, scope=WORKSPACE)
    fake_registry = {
        s_lint.name: s_lint,
        s_test.name: s_test,
        s_ws.name: s_ws,
    }
    monkeypatch.setattr(_steps, "_STEPS", fake_registry)
    monkeypatch.setattr(_steps, "judges", lambda ctx: tuple(fake_registry))
    monkeypatch.setattr(_steps, "rewriters", lambda ctx: ())
    monkeypatch.setattr(_steps, "narrowings", lambda: ())
    monkeypatch.setattr(_steps, "with_files", lambda names, ctx: names)
    monkeypatch.setattr(
        _steps,
        "judges_unit",
        lambda record, package: True,
    )
    monkeypatch.setattr(
        _steps,
        "judges_package",
        lambda record, ctx, package: True,
    )
    monkeypatch.setattr(
        _steps,
        "reads_files",
        lambda record, ctx, paths: True,
    )
    return s_lint, s_test, s_ws


def test_desk_check_narrows_and_revert_prints_nothing_to_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Desk gate writes proved-local, skips unchanged, narrows edits, skips revert."""
    _, clone = _make_workspace(tmp_path)
    store = _desk_store(clone)
    executed: list[tuple[str, str]] = []
    _install_fake_steps(monkeypatch, executed)
    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: clone)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)
    monkeypatch.delenv("CI", raising=False)

    # 1. Cold desk run: executes every unit and writes proved-local.
    _quality.check()
    out1 = capsys.readouterr().out
    assert "proved: wrote" in out1 and "proved-local" in out1
    assert {tgt for step, tgt in executed if step == "test.fake"} == {
        "packages/alone",
        "packages/base",
        "packages/consumer",
    }

    # 2. Second run on unchanged tree: skips everything with "nothing to run".
    executed.clear()
    _quality.check()
    out2 = capsys.readouterr().out
    assert executed == []
    assert "nothing to run" in out2

    # 3. Commit an edit in packages/alone: only alone (plus workspace step) runs.
    (clone / "packages" / "alone" / "src" / "alone" / "mod.py").write_text(
        "alone = 2\n"
    )
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "feat: update alone")
    executed.clear()
    _quality.check()
    out3 = capsys.readouterr().out
    assert ("lint.fake", "packages/alone") in executed
    assert ("test.fake", "packages/alone") in executed
    assert ("lint.fake", "packages/base") not in executed
    assert ("test.fake", "packages/base") not in executed
    assert ("test.fake", "packages/consumer") not in executed
    assert "proved: wrote" in out3

    # 4. Revert the last commit: hits prior fingerprint in KEEP_READ_SETS -> nothing!
    _git(clone, "revert", "--no-edit", "HEAD")
    executed.clear()
    _quality.check()
    out4 = capsys.readouterr().out
    assert executed == []
    assert "nothing to run" in out4

    # 5. --full overrides the proved record and runs every unit.
    executed.clear()
    _quality.check(full=True)
    assert {tgt for step, tgt in executed if step == "test.fake"} == {
        "packages/alone",
        "packages/base",
        "packages/consumer",
    }


def test_ci_main_push_copies_branch_rows_and_item_blobs_and_skips_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Main push copies green branch unit rows + item read-sets and skips the gate."""
    _, clone = _make_workspace(tmp_path)
    store = _ci_store(clone)
    executed: list[tuple[str, str]] = []
    s_lint, s_test, s_ws = _install_fake_steps(monkeypatch, executed)
    plat = _plat()
    leg_label = "check-ubuntu-latest-3.14"
    leg_slug = "check-ubuntu-latest-3-14"

    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)
    monkeypatch.setattr(_proved, "current_platform", lambda leg="", **_: plat)

    # Seed lingering branch ref proved/feat-copy/<leg> with all unit rows + 1 item row.
    packages = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=packages)
    fp_cache = _proved.FingerprintContext.for_root(clone, packages)
    branch_obs: list[_proved.Observation] = []
    for pkg in packages:
        for rec in (s_lint, s_test):
            branch_obs.append(
                _proved.Observation(
                    step=rec.name,
                    target=pkg.path,
                    verdict=_proved.GREEN,
                    fingerprint=_proved.step_fingerprint(
                        rec, ctx, pkg.path, cache=fp_cache
                    ),
                    platform=plat,
                    run="8801",
                    sha="a" * 40,
                    branch="feat/copy",
                    attempt="1",
                    trigger="gate",
                    when="2026-12-03T12:00:00.000000+00:00",
                )
            )
    branch_obs.append(
        _proved.Observation(
            step=s_ws.name,
            target=".",
            verdict=_proved.GREEN,
            fingerprint=_proved.step_fingerprint(s_ws, ctx, ".", cache=fp_cache),
            platform=plat,
            run="8801",
            sha="a" * 40,
            branch="feat/copy",
            attempt="1",
            trigger="gate",
            when="2026-12-03T12:00:00.000000+00:00",
        )
    )
    item_rs = _proved.ItemReadSet(
        files={"packages/base/src/base/mod.py": "1" * 64},
        absent=(),
    )
    branch_obs.append(
        _proved.Observation(
            step="test.fake",
            target="packages/base/tests/test_base.py",
            verdict=_proved.GREEN,
            fingerprint=item_rs.fingerprint(),
            platform=plat,
            run="8801",
            sha="a" * 40,
            branch="feat/copy",
            attempt="1",
            trigger="gate",
            when="2026-12-03T12:00:00.000000+00:00",
            read_set=item_rs,
        )
    )
    assert (
        _proved.write_observations(
            clone, branch_obs, base="feat-copy", leg=leg_slug, store=store
        )
        == ""
    )

    # Main push on the same tree copies the branch rows and skips the entire gate.
    main_run = RunContext(
        "github",
        "8802",
        "push",
        "refs/heads/main",
        head_sha="b" * 40,
        leg=leg_label,
        attempt="1",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: main_run)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _quality.check()
    out = capsys.readouterr().out
    assert executed == []
    assert "spooled 7 unit(s) from branch record for proved/main/" in out
    assert "skipping the gate" in out
    assert _scope.leg_scope(clone).scope == _scope.VERIFIED

    # Bundle the leg artifact and run gate's fold_run to flush the spooled rows to main.
    from livery.workshop import _fold, _metrics

    _lines, why = _metrics.put_leg(
        clone,
        main_run,
        job="check (ubuntu-latest, 3.14)",
        label=leg_label,
        trace=clone / "none.json",
    )
    assert why == ""
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda root: store)
    _fold.fold_run(clone, main_run, folders={})

    # Verify proved/main/<leg> now has the copied unit rows AND item read-set blob.
    main_rows, why = _proved.read_unit_rows(
        clone, base="main", leg=leg_slug, store=store
    )
    assert why == ""
    by_unit = {r.unit: r for r in main_rows}
    assert "lint.fake@packages/base" in by_unit
    assert "test.fake@packages/base/tests/test_base.py" in by_unit
    assert by_unit["lint.fake@packages/base"].entries[0].counts["green"] == 1

    # Copying the exact same observation again is idempotent (no double-count).
    assert (
        _proved.copy_branch_rows_to_main(
            clone,
            observations=branch_obs[:1],
            leg=leg_slug,
            store=store,
        )
        == ""
    )
    main_rows_after, _ = _proved.read_unit_rows(
        clone, base="main", leg=leg_slug, store=store
    )
    by_unit_after = {r.unit: r for r in main_rows_after}
    assert by_unit_after["lint.fake@packages/base"].entries[0].counts["green"] == 1


def test_ci_partial_proved_skip_sets_affected_marker_for_running_tests_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial CI skip narrows steps and marks only running test packages affected."""
    _, clone = _make_workspace(tmp_path)
    store = _ci_store(clone)
    executed: list[tuple[str, str]] = []
    s_lint, s_test, s_ws = _install_fake_steps(monkeypatch, executed)
    plat = _plat()
    leg_label = "check-ubuntu-latest-3.14"
    leg_slug = "check-ubuntu-latest-3-14"

    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)
    monkeypatch.setattr(_proved, "current_platform", lambda leg="", **_: plat)

    # Seed main with all units green before editing packages/alone.
    packages = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=packages)
    fp_cache = _proved.FingerprintContext.for_root(clone, packages)
    seed_obs = [
        _proved.Observation(
            step=rec.name,
            target=pkg.path,
            verdict=_proved.GREEN,
            fingerprint=_proved.step_fingerprint(rec, ctx, pkg.path, cache=fp_cache),
            platform=plat,
            run="9001",
            sha="a" * 40,
            branch="main",
            attempt="1",
            trigger="gate",
        )
        for pkg in packages
        for rec in (s_lint, s_test)
    ]
    seed_obs.append(
        _proved.Observation(
            step=s_ws.name,
            target=".",
            verdict=_proved.GREEN,
            fingerprint=_proved.step_fingerprint(s_ws, ctx, ".", cache=fp_cache),
            platform=plat,
            run="9001",
            sha="a" * 40,
            branch="main",
            attempt="1",
            trigger="gate",
        )
    )
    assert (
        _proved.write_observations(
            clone, seed_obs, base="main", leg=leg_slug, store=store
        )
        == ""
    )

    # Edit packages/alone on a PR branch.
    (clone / "packages" / "alone" / "src" / "alone" / "mod.py").write_text(
        "alone = 99\n"
    )
    pr_run = RunContext(
        "github",
        "9002",
        "pull_request",
        "refs/pull/42/merge",
        head_sha="c" * 40,
        head_ref="feat/alone",
        base_ref="main",
        leg=leg_label,
        attempt="1",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    _quality.check()

    # Only packages/alone (and workspace step) ran; base & consumer were skipped.
    assert ("lint.fake", "packages/alone") in executed
    assert ("test.fake", "packages/alone") in executed
    assert ("test.fake", "packages/base") not in executed
    assert ("test.fake", "packages/consumer") not in executed

    # Coverage leg marker lists ONLY packages/alone (never proved packages!).
    scope = _scope.leg_scope(clone)
    assert scope.scope == _scope.AFFECTED
    assert scope.packages == ("packages/alone",)


def test_steps_varying_over_nothing_run_on_the_primary_runner_and_honor_degrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step varying over nothing skips other CI runners, and moves on degrade."""
    _, clone = _make_workspace(tmp_path)
    (clone / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python"]\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n',
        encoding="utf-8",
    )
    packages = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=packages)
    s_pi = StepRecord(
        "pi",
        "lint",
        lambda _c: None,
        scope=PACKAGE,
        variants=(),
    )
    s_host = StepRecord(
        "host",
        "test",
        lambda _c: None,
        scope=PACKAGE,
    )
    monkeypatch.setattr(_steps, "judges", lambda _c: ("lint.pi", "test.host"))
    monkeypatch.setattr(
        _steps,
        "_STEPS",
        {"lint.pi": s_pi, "test.host": s_host},
    )
    monkeypatch.setattr(
        _steps,
        "step_for",
        lambda name: {"lint.pi": s_pi, "test.host": s_host}[name],
    )
    monkeypatch.setattr(_steps, "judges_unit", lambda _r, _p: True)
    monkeypatch.setattr(_steps, "reads_files", lambda _r, _c, _t: True)

    # Local desk (run=None): both steps stay.
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    assert _steps.on_this_runner(("lint.pi", "test.host"), ctx) == (
        "lint.pi",
        "test.host",
    )
    assert {r.name for r, _ in _quality._candidate_units(ctx)} == {
        "lint.pi",
        "test.host",
    }

    # Primary CI runner (ubuntu-latest): both steps run.
    ubuntu_run = RunContext(
        "github",
        "500",
        "pull_request",
        "refs/pull/1/merge",
        leg="check-ubuntu-latest-3.14",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ubuntu_run)
    assert _steps.on_this_runner(("lint.pi", "test.host"), ctx) == (
        "lint.pi",
        "test.host",
    )
    assert {r.name for r, _ in _quality._candidate_units(ctx)} == {
        "lint.pi",
        "test.host",
    }

    # Non-primary CI runners (macos-latest, windows-latest): lint.pi skips.
    for leg in ("check-macos-latest-3.14", "check-windows-latest-3.14"):
        other_run = RunContext(
            "github", "500", "pull_request", "refs/pull/1/merge", leg=leg
        )
        monkeypatch.setattr(
            "livery.workshop._ci_context.run_context", lambda r=other_run: r
        )
        assert _steps.on_this_runner(("lint.pi", "test.host"), ctx) == ("test.host",)
        assert {r.name for r, _ in _quality._candidate_units(ctx)} == {"test.host"}

    # Degraded ubuntu-latest promotes macos-latest to primary for lint.pi.
    monkeypatch.setenv("LIVERY_SKIP_RUNNERS", "ubuntu-latest@2099-01-01T00:00:00Z")
    mac_run = RunContext(
        "github",
        "501",
        "pull_request",
        "refs/pull/1/merge",
        leg="check-macos-latest-3.14",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: mac_run)
    assert _steps.on_this_runner(("lint.pi", "test.host"), ctx) == (
        "lint.pi",
        "test.host",
    )
    win_run = RunContext(
        "github",
        "501",
        "pull_request",
        "refs/pull/1/merge",
        leg="check-windows-latest-3.14",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: win_run)
    assert _steps.on_this_runner(("lint.pi", "test.host"), ctx) == ("test.host",)


def test_a_desk_reuses_linux_ci_proofs_of_steps_varying_over_nothing(
    tmp_path: Path,
) -> None:
    """A macOS desk reuses a Linux CI proof only where the step varies over no OS."""
    _, clone = _make_workspace(tmp_path)
    packages = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=packages)
    s_pi = StepRecord(
        "pi",
        "lint",
        lambda _c: None,
        scope=PACKAGE,
        variants=(),
    )
    s_host = StepRecord(
        "host",
        "test",
        lambda _c: None,
        scope=PACKAGE,
    )
    linux_plat = _proved.Platform(os="Linux", image="ubuntu26", python="3.14.4")
    mac_plat = _proved.Platform(os="darwin", image="25.5.0", python="3.14.6")
    old_mac = _proved.Platform(os="darwin", image="25.5.0", python="3.13.2")

    fp_cache = _proved.FingerprintContext.for_root(clone, packages)
    store = _ci_store(clone)
    obs = [
        _proved.Observation(
            step=rec.name,
            target="packages/base",
            verdict=_proved.GREEN,
            fingerprint=_proved.step_fingerprint(
                rec, ctx, "packages/base", cache=fp_cache
            ),
            platform=linux_plat,
            run="600",
            sha="a" * 40,
            branch="main",
        )
        for rec in (s_pi, s_host)
    ]
    assert (
        _proved.write_observations(
            clone,
            obs,
            base=_proved.MAIN,
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )

    desk_store = _desk_store(clone)
    candidates = [(s_pi, "packages/base"), (s_host, "packages/base")]
    primary, branch_rows, why = _proved.lookup_proved_rows_for_decision(
        clone,
        run=None,
        platform=mac_plat,
        store=desk_store,
        step_variants={"lint.pi": ()},
    )
    assert why == ""
    decision = _proved.decide_units(
        ctx,
        candidate_units=candidates,
        primary_rows=primary,
        branch_rows=branch_rows,
        platform=mac_plat,
        exact_image=False,
        fp_cache=fp_cache,
    )
    assert decision.proved == frozenset({"lint.pi@packages/base"})
    assert [(r.name, t) for r, t, _ in decision.running] == [
        ("test.host", "packages/base")
    ]

    # Another Python minor matches too: the step does not vary over it.
    primary_old, branch_old, why_old = _proved.lookup_proved_rows_for_decision(
        clone,
        run=None,
        platform=old_mac,
        store=desk_store,
        step_variants={"lint.pi": ()},
    )
    assert why_old == ""
    dec_old = _proved.decide_units(
        ctx,
        candidate_units=candidates,
        primary_rows=primary_old,
        branch_rows=branch_old,
        platform=old_mac,
        exact_image=False,
        fp_cache=fp_cache,
    )
    assert dec_old.proved == frozenset({"lint.pi@packages/base"})


def test_installed_steps_declare_what_they_vary_over() -> None:
    """Each installed step names the dimensions its verdict depends on."""
    from livery.workshop._extensions import installed_declaration, ships_declaration

    # Built-in steps in workshop base.
    assert _steps.step_for("drift.check").variants == ()
    for name in (
        "provenance.check",
        "security.check",
        "layering.graph",
        "layering.base-imports-no-extension",
        "layering.sibling-references",
    ):
        assert _steps.step_for(name).variants == (), name

    expected: dict[str, dict[str, tuple[str, ...]]] = {
        "ruff": {"format.ruff": (), "lint.ruff": ()},
        "clang-format": {"format.clang-format": ()},
        "clang-tidy": {"lint.clang-tidy": ("os",)},
        "ty": {"typecheck.ty": ()},
        "pyrefly": {"typecheck.pyrefly": ()},
        "mypy": {"typecheck.mypy": ()},
        "basedpyright": {
            "typecheck.basedpyright": (),
            "typecomplete.basedpyright": (),
        },
        "astro": {
            "typecheck.astro": (),
            "build.astro": (),
        },
        "rumdl": {"format.rumdl": (), "lint.rumdl": ()},
        "typos": {"lint.typos": ()},
        "docs": {"lint.doclinks": ()},
        "mkdocstrings": {"lint.docrefs": (), "lint.docstrings": ()},
        "pytest": {
            "test.pytest": ("os", "python"),
            "examples.pytest": ("os", "python"),
        },
        "python": {
            "layering.private-reaches": (),
            "layering.runner-terminal": (),
            "layering.declared-imports": (),
            "lint.path-sort": (),
            "lint.no-kill-zero": (),
            "lint.platform-scoping": (),
            "lint.toml-reads": (),
            "test.python": ("os", "python"),
            "build.python": ("os", "python"),
        },
        "nextest": {"test.nextest": ("os",)},
        "clippy": {"lint.clippy": ("os",)},
        "kani": {"lint.kani": ()},
        "toolroom-registry": {
            "security.toolroom-keys": (),
            "security.toolroom-immutability": (),
        },
    }
    for ext, checks in expected.items():
        if not ships_declaration(ext):
            continue
        decl = installed_declaration(ext)
        assert decl is not None, ext
        by_name = {rec.name: rec for recs in decl.phases.values() for rec in recs}
        for step_name, want in checks.items():
            assert by_name[step_name].variants == want, (ext, step_name)


def test_unrecorded_item_read_set_fingerprint_keys_on_fallback_alone() -> None:
    """Unrecorded ItemReadSet fingerprints depend strictly on fallback_fingerprint."""
    rs_a = _proved.ItemReadSet(
        files={"packages/base/src/base/mod.py": "d1", "extra/a.py": "x"},
        absent=("ghost/one.py",),
        dirs={"packages/base": "dir1"},
        dists={"pytest": "9.0"},
        native_tools=("git:2.47",),
        unrecorded=True,
        fallback_fingerprint="closure-abc123",
    )
    rs_b = _proved.ItemReadSet(
        files={"packages/base/src/base/mod.py": "d2"},
        absent=("ghost/two.py", "ghost/three.py"),
        dirs={".": "other-os-digest"},
        dists={"pytest": "9.1"},
        native_tools=("git:2.48",),
        unrecorded=True,
        fallback_fingerprint="closure-abc123",
    )
    rs_different = _proved.ItemReadSet(
        files={},
        unrecorded=True,
        fallback_fingerprint="closure-def456",
    )
    assert rs_a.fingerprint() == rs_b.fingerprint()
    assert rs_a.fingerprint() != rs_different.fingerprint()
    # Recorded items still hash their full read-set fields.
    rs_rec_1 = _proved.ItemReadSet(files={"a.py": "1"}, unrecorded=False)
    rs_rec_2 = _proved.ItemReadSet(files={"a.py": "2"}, unrecorded=False)
    assert rs_rec_1.fingerprint() != rs_rec_2.fingerprint()


def test_proved_item_keys_bounds_sharded_reads_and_preserves_since(
    tmp_path: Path,
) -> None:
    """proved_item_keys exposes the canonical key K bounded by before on shards."""
    from datetime import UTC, datetime, timedelta

    _, clone = _make_workspace(tmp_path)
    store = _ci_store(clone)
    plat = _plat()
    leg = "check-ubuntu-latest-3.14"
    item = "packages/base/tests/test_base.py"

    rs_v1 = _proved.ItemReadSet(
        files={
            "packages/base/src/base/mod.py": file_digest(
                clone, "packages/base/src/base/mod.py"
            )
        }
    )
    k1 = rs_v1.fingerprint()
    t_base = datetime(2026, 12, 19, 1, 0, tzinfo=UTC)
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=item,
                    verdict=_proved.GREEN,
                    fingerprint=k1,
                    platform=plat,
                    run="800",
                    sha="a" * 40,
                    branch="main",
                    when=t_base.isoformat(),
                    read_set=rs_v1,
                )
            ],
            base=_proved.MAIN,
            leg=leg,
            store=store,
        )
        == ""
    )

    # A later run re-records k1 (preserving its earlier since) and also records
    # a post-bound second item after the shard checkout timestamp.
    item_late = "packages/alone/tests/test_alone.py"
    rs_late = _proved.ItemReadSet(
        files={
            "packages/alone/src/alone/mod.py": file_digest(
                clone, "packages/alone/src/alone/mod.py"
            )
        }
    )
    k_late = rs_late.fingerprint()
    t_late = t_base + timedelta(minutes=30)
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=item,
                    verdict=_proved.GREEN,
                    fingerprint=k1,
                    platform=plat,
                    run="801",
                    sha="b" * 40,
                    branch="main",
                    when=t_late.isoformat(),
                    read_set=rs_v1,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target=item_late,
                    verdict=_proved.GREEN,
                    fingerprint=k_late,
                    platform=plat,
                    run="801",
                    sha="b" * 40,
                    branch="main",
                    when=t_late.isoformat(),
                    read_set=rs_late,
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=store,
        )
        == ""
    )

    # Bound between t_base and t_late: item is proved via preserved since=t_base,
    # while item_late (first recorded at t_late) is hidden from the bounded view.
    t_mid = t_base + timedelta(minutes=10)
    run_ctx = RunContext("github", "802", "pull_request", "refs/pull/1/merge", leg=leg)
    bounded, bounded_why = _proved.proved_item_keys(
        clone,
        [item, item_late],
        step="test.pytest",
        run=run_ctx,
        platform=plat,
        before=t_mid,
        store=store,
    )
    assert bounded_why == ""
    assert bounded == {item: k1}

    # Unbounded view sees both items.
    unbounded, unbounded_why = _proved.proved_item_keys(
        clone,
        [item, item_late],
        step="test.pytest",
        run=run_ctx,
        platform=plat,
        store=store,
    )
    assert unbounded_why == ""
    assert unbounded == {item: k1, item_late: k_late}


def test_sweep_proved_store_prunes_selection_off_item_rows_and_keeps_selection_on(
    tmp_path: Path,
) -> None:
    """sweep_proved_store drops item rows for selection='off' packages and orphans."""
    from datetime import UTC, datetime

    _, clone = _make_workspace(tmp_path)
    # Mark packages/base as selection="off" and packages/alone as selection="on".
    base_contract = clone / "packages" / "base" / "workshop.toml"
    base_contract.write_text(
        base_contract.read_text(encoding="utf-8") + '\n[tests]\nselection = "off"\n',
        encoding="utf-8",
    )
    alone_contract = clone / "packages" / "alone" / "workshop.toml"
    alone_contract.write_text(
        alone_contract.read_text(encoding="utf-8") + '\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )

    store = _ci_store(clone)
    plat = _plat()
    leg = "check-ubuntu-latest-3.14"
    now = datetime.now(UTC)
    now_iso = now.isoformat()

    rs_off = _proved.ItemReadSet(files={"packages/base/src/base/mod.py": "d-off"})
    rs_on = _proved.ItemReadSet(files={"packages/alone/src/alone/mod.py": "d-on"})
    off_item = "packages/base/tests/test_base.py"
    on_item = "packages/alone/tests/test_alone.py"

    observations = [
        # Unit-level row on packages/base must stay even though selection="off".
        _proved.Observation(
            step="test.pytest",
            target="packages/base",
            verdict=_proved.GREEN,
            fingerprint="unit-fp-base",
            platform=plat,
            run="900",
            sha="a" * 40,
            branch="main",
            when=now_iso,
        ),
        _proved.Observation(
            step="test.pytest",
            target=off_item,
            verdict=_proved.GREEN,
            fingerprint=rs_off.fingerprint(),
            platform=plat,
            run="900",
            sha="a" * 40,
            branch="main",
            when=now_iso,
            read_set=rs_off,
        ),
        _proved.Observation(
            step="test.pytest",
            target=on_item,
            verdict=_proved.GREEN,
            fingerprint=rs_on.fingerprint(),
            platform=plat,
            run="900",
            sha="a" * 40,
            branch="main",
            when=now_iso,
            read_set=rs_on,
        ),
    ]
    assert (
        _proved.write_observations(
            clone, observations, base=_proved.MAIN, leg=leg, store=store
        )
        == ""
    )
    assert (
        _proved.write_observations(
            clone, observations, base="feat/keep", leg=leg, store=store
        )
        == ""
    )

    lines = _proved.sweep_proved_store(clone, store=store, now=now)
    assert any("row" in line for line in lines)

    # Remote main pruned the selection="off" item row and its orphaned read-set blob,
    # while keeping the package unit row and the selection="on" item row + blob.
    main_found = _proved.FAMILY.at(_proved.MAIN, git.slug(leg)).rows(store)
    main_targets = {_proved.UnitRow.from_dict(r.data).target for r in main_found.rows}
    assert "packages/base" in main_targets
    assert on_item in main_targets
    assert off_item not in main_targets
    assert _proved.read_set_blob_name(rs_on.fingerprint()) in main_found.blob_bytes
    assert _proved.read_set_blob_name(rs_off.fingerprint()) not in main_found.blob_bytes

    # Feature branches are untouched by current workspace selection="off" pruning.
    branch_found = _proved.FAMILY.at(git.slug("feat/keep"), git.slug(leg)).rows(store)
    branch_targets = {
        _proved.UnitRow.from_dict(r.data).target for r in branch_found.rows
    }
    assert off_item in branch_targets
    assert on_item in branch_targets


def test_changed_listing_dirs_exact_and_fallback_behavior(tmp_path: Path) -> None:
    """_changed_listing_dirs narrows to directories whose direct children moved."""
    _, clone = _make_workspace(tmp_path)
    (clone / "notes").mkdir()
    (clone / "notes" / "init.md").write_text("# Init\n", encoding="utf-8")
    _git(clone, "add", "notes/init.md")
    _git(clone, "commit", "-q", "-m", "add notes")
    base_sha = _git(clone, "rev-parse", "HEAD")

    # 1. Modifying an existing file changes 0 directory listings with before.
    (clone / "notes" / "init.md").write_text("# Updated\n", encoding="utf-8")
    assert (
        _proved._changed_listing_dirs(
            clone, frozenset({"notes/init.md"}), before=base_sha
        )
        == set()
    )

    # 2. Adding a file inside existing notes/ changes ONLY "notes" (not "."),
    #    both with before and without before (because init.md is an untouched sibling).
    (clone / "notes" / "new.md").write_text("# New\n", encoding="utf-8")
    assert _proved._changed_listing_dirs(
        clone, frozenset({"notes/new.md"}), before=base_sha
    ) == {"notes"}
    assert _proved._changed_listing_dirs(
        clone, frozenset({"notes/new.md"}), before=""
    ) == {"notes"}

    # 3. Adding a file inside a brand-new top-level directory changes both the
    #    directory and "." (both with and without before).
    (clone / "brandnew").mkdir()
    (clone / "brandnew" / "a.md").write_text("# A\n", encoding="utf-8")
    assert _proved._changed_listing_dirs(
        clone, frozenset({"brandnew/a.md"}), before=base_sha
    ) == {"brandnew", "."}
    assert _proved._changed_listing_dirs(
        clone, frozenset({"brandnew/a.md"}), before=""
    ) == {"brandnew", "."}

    # 4. Deleting the only file in a committed directory changes both it and ".".
    _git(clone, "add", "brandnew/a.md")
    _git(clone, "commit", "-q", "-m", "add brandnew")
    with_brandnew = _git(clone, "rev-parse", "HEAD")
    _git(clone, "rm", "-q", "brandnew/a.md")
    assert _proved._changed_listing_dirs(
        clone, frozenset({"brandnew/a.md"}), before=with_brandnew
    ) == {"brandnew", "."}
