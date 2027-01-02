"""Phase B2 proved record tests: concurrency and skipped-never-green first."""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path

import pytest

from livery import git
from livery.footman import Failed
from livery.git.testing import seeded
from livery.workshop import _proved, _quality, _steps, _store_tasks
from livery.workshop._ci_context import RunContext
from livery.workshop._packages import discover_packages
from livery.workshop._phases import PhaseContext
from livery.workshop._steps import PACKAGE, StepRecord, register_step
from livery.workshop_sdk import clean_relpath, locked_closures


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _build_bare_and_clones(base: Path, *, count: int) -> None:
    origin = base / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-q", "--initial-branch=main")
    seed = base / "seed"
    _git(base, "clone", "-q", str(origin), str(seed))
    _git(seed, "config", "user.name", "tester")
    _git(seed, "config", "user.email", "tester@example.invalid")
    _git(seed, "config", "commit.gpgsign", "false")
    (seed / "workshop.toml").write_text("[workspace]\n")
    _git(seed, "add", "workshop.toml")
    _git(seed, "commit", "-q", "-m", "init")
    _git(seed, "push", "-q", "-u", "origin", "main")
    for index in range(count):
        clone = base / f"clone-{index}"
        _git(base, "clone", "-q", str(origin), str(clone))
        _git(clone, "config", "user.name", "tester")
        _git(clone, "config", "user.email", "tester@example.invalid")
        _git(clone, "config", "commit.gpgsign", "false")


def _bare_and_clones(tmp_path: Path, count: int = 2) -> tuple[Path, list[Path]]:
    """A bare origin repo with one initial commit and *count* working clones."""
    seeded(_build_bare_and_clones, tmp_path, count=count)
    clones = [tmp_path / f"clone-{index}" for index in range(count)]
    return tmp_path / "origin.git", clones


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _obs(
    step: str,
    target: str,
    verdict: str,
    *,
    fp: str = "a" * 64,
    run: str = "100",
    sha: str = "1" * 40,
    branch: str = "main",
    when: str = "2026-12-03T10:00:00Z",
) -> _proved.Observation:
    return _proved.Observation(
        step=step,
        target=target,
        verdict=verdict,
        fingerprint=fp,
        platform=_proved.Platform("ubuntu-latest", "ubuntu24:20261201.1", "3.14.6"),
        run=run,
        sha=sha,
        branch=branch,
        attempt="1",
        trigger="gate",
        when=when,
    )


# --- Required B2 acceptance tests first (concurrency + skipped != green) ------


def test_two_writers_of_one_ref_both_land(tmp_path: Path) -> None:
    """Two concurrent writers to the same proved ref both land via CAS merge."""
    _, (clone_a, clone_b) = _bare_and_clones(tmp_path, count=2)
    barrier = threading.Barrier(2)
    errors: list[str] = []

    def writer(clone: Path, step_name: str, shared_verdict: str, run_id: str) -> None:
        barrier.wait()
        why = _proved.write_observations(
            clone,
            [
                _obs(step_name, "packages/a", _proved.GREEN, run=run_id),
                _obs("shared.step", "packages/a", shared_verdict, run=run_id),
            ],
            base="main",
            leg="check-ubuntu-latest-3.14",
            store=_ci_store(clone),
        )
        if why:
            errors.append(f"{step_name}: {why}")

    t_a = threading.Thread(
        target=writer, args=(clone_a, "lint.a", _proved.GREEN, "101")
    )
    t_b = threading.Thread(target=writer, args=(clone_b, "lint.b", _proved.RED, "102"))
    t_a.start()
    t_b.start()
    t_a.join()
    t_b.join()
    assert errors == []

    rows, why = _proved.read_unit_rows(
        clone_a,
        base="main",
        leg="check-ubuntu-latest-3.14",
        store=_ci_store(clone_a),
    )
    assert why == ""
    by_unit = {row.unit: row for row in rows}
    assert "lint.a@packages/a" in by_unit
    assert "lint.b@packages/a" in by_unit
    shared = by_unit["shared.step@packages/a"].latest
    assert shared is not None
    # Both concurrent writes to the same unit and fingerprint accumulated counts.
    assert shared.counts[_proved.GREEN] == 1
    assert shared.counts[_proved.RED] == 1
    assert shared.flaky is True


def test_a_skipped_step_writes_skipped_not_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Steps skipped by options, missing files, or failed deps write skipped."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python")
    _, (clone,) = _bare_and_clones(tmp_path, count=1)
    (clone / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    pkg = clone / "packages" / "one"
    (pkg / "src" / "one").mkdir(parents=True)
    (pkg / "src" / "one" / "__init__.py").write_text("x = 1\n")
    (pkg / "workshop.toml").write_text(
        'name = "acme-one"\n\n[phases.lint.acme-off]\nenabled = false\n'
    )
    (pkg / "pyproject.toml").write_text('[project]\nname = "acme-one"\n')
    _git(clone, "add", "packages")
    _git(clone, "commit", "-q", "-m", "add package")

    state = _steps.snapshot()
    try:
        _steps.restore({})

        def ok_body(ctx: PhaseContext) -> None:
            del ctx

        def fail_body(ctx: PhaseContext) -> None:
            del ctx
            raise Failed("boom")

        # 1. Step turned off in package workshop.toml -> skipped.
        register_step(
            StepRecord(
                "acme-off",
                "lint",
                ok_body,
                scope=PACKAGE,
                extensions=("python",),
            )
        )
        # 2. Step that runs and succeeds -> green.
        register_step(
            StepRecord(
                "acme-pass",
                "lint",
                ok_body,
                scope=PACKAGE,
                extensions=("python",),
            )
        )
        # 3. Step that fails -> red, and downstream step waiting on it -> skipped.
        register_step(
            StepRecord(
                "acme-fail",
                "lint",
                fail_body,
                scope=PACKAGE,
                extensions=("python",),
            )
        )
        register_step(
            StepRecord(
                "acme-after",
                "lint",
                ok_body,
                scope=PACKAGE,
                extensions=("python",),
                after=("lint.acme-fail",),
            )
        )

        run = RunContext(
            forge="github",
            run_id="555",
            event="push",
            ref="refs/heads/main",
            head_sha="9" * 40,
            leg="check-ubuntu-latest-3.14",
            attempt="1",
        )
        monkeypatch.setattr(
            "livery.workshop._ci_context.run_context", lambda environ=None: run
        )
        monkeypatch.setattr(
            "livery.workshop._ci_context.state_store", lambda root: _ci_store(root)
        )

        packages = discover_packages(clone)
        ctx = PhaseContext(root=clone, packages=packages)
        with pytest.raises(Failed):
            _quality.walk(ctx, record_proved=True)
    finally:
        _steps.restore(state)

    # Check legs spool proved observations into .workshop/leg/ so check needs
    # no write permission; ci.leg bundles them and gate's fold_run flushes them.
    from livery.workshop import _fold, _metrics

    _lines, why = _metrics.put_leg(
        clone,
        run,
        job="check (ubuntu-latest, 3.14)",
        label=run.leg,
        trace=clone / "none.json",
    )
    assert why == ""
    monkeypatch.setattr(
        "livery.workshop._fold.state_store", lambda root: _ci_store(root)
    )
    _fold.fold_run(clone, run, folders={})

    rows, why = _proved.read_unit_rows(
        clone,
        base="main",
        leg="check-ubuntu-latest-3.14",
        store=_ci_store(clone),
    )
    assert why == ""
    verdicts = {row.unit: row.latest.verdict for row in rows if row.latest is not None}
    assert verdicts["lint.acme-off@packages/one"] == _proved.SKIPPED
    assert verdicts["lint.acme-after@packages/one"] == _proved.SKIPPED
    assert verdicts["lint.acme-fail@packages/one"] == _proved.RED
    assert verdicts["lint.acme-pass@packages/one"] == _proved.GREEN


# --- Retention cap, store.show proved --run, and desk mirroring --------------


def test_unit_retains_only_newest_keep_read_sets(tmp_path: Path) -> None:
    """Each unit keeps at most KEEP_READ_SETS (3) distinct fingerprints."""
    _, (clone,) = _bare_and_clones(tmp_path, count=1)
    store = _ci_store(clone)
    for index in range(5):
        why = _proved.write_observations(
            clone,
            [
                _obs(
                    "lint.ruff",
                    "packages/a",
                    _proved.GREEN,
                    fp=f"{index:064x}",
                    run=str(200 + index),
                    when=f"2026-12-03T10:0{index}:00Z",
                )
            ],
            base="main",
            leg="check-ubuntu-latest-3.14",
            store=store,
        )
        assert why == ""
    rows, why = _proved.read_unit_rows(
        clone, base="main", leg="check-ubuntu-latest-3.14", store=store
    )
    assert why == "" and len(rows) == 1
    assert len(rows[0].entries) == _proved.KEEP_READ_SETS
    assert [e.run for e in rows[0].entries] == ["204", "203", "202"]


def test_store_show_proved_lists_a_runs_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`fm store.show proved --run=<id>` lists every row written by that run."""
    _, (clone,) = _bare_and_clones(tmp_path, count=1)
    store = _ci_store(clone)
    assert (
        _proved.write_observations(
            clone,
            [
                _obs("lint.ruff", "packages/a", _proved.GREEN, run="777"),
                _obs("typecheck.mypy", "packages/a", _proved.SKIPPED, run="777"),
                _obs("lint.ruff", "packages/b", _proved.GREEN, run="888"),
            ],
            base="main",
            leg="check-ubuntu-latest-3.14",
            store=store,
        )
        == ""
    )
    monkeypatch.setattr(
        "livery.workshop._store_tasks.state_store", lambda root: _ci_store(root)
    )
    monkeypatch.setattr(
        "livery.workshop._ci_context.state_store", lambda root: _ci_store(root)
    )

    lines = _store_tasks.show_flow(clone, "proved", run="777")
    joined = "\n".join(lines)
    assert "proved (run 777): 2 row(s)" in joined
    assert "lint.ruff@packages/a" in joined
    assert "typecheck.mypy@packages/a" in joined
    assert "packages/b" not in joined

    raw_json = _store_tasks.show_flow(clone, "proved", run="777", as_json=True)
    parsed = json.loads(raw_json[0])
    assert [item["unit"] for item in parsed] == [
        "lint.ruff@packages/a",
        "typecheck.mypy@packages/a",
    ]
    assert [item["verdict"] for item in parsed] == ["green", "skipped"]


def test_step_fingerprint_moves_when_source_or_tool_version_moves(
    tmp_path: Path,
) -> None:
    """Step fingerprint changes when a read file or pinned tool version changes."""
    root = tmp_path / "ws"
    pkg = root / "packages" / "one"
    (pkg / "src" / "one").mkdir(parents=True)
    (pkg / "src" / "one" / "__init__.py").write_text("x = 1\n")
    (pkg / "workshop.toml").write_text('name = "acme-one"\n')
    (root / "workshop.toml").write_text("[workspace]\n")
    (root / "toolroom.lock").write_text(
        'schema = 1\nhosts = []\n\n[tools.ruff]\nversion = "0.15.0"\n'
    )
    _git(root, "init", "-q")

    record = StepRecord(
        "ruff", "lint", lambda ctx: None, scope=PACKAGE, tools=("ruff",)
    )
    packages = discover_packages(root)
    ctx = PhaseContext(root=root, packages=packages)
    fp1 = _proved.step_fingerprint(record, ctx, "packages/one")
    assert len(fp1) == 64

    # Same tree -> identical fingerprint.
    assert _proved.step_fingerprint(record, ctx, "packages/one") == fp1

    # Editing source moves the fingerprint.
    (pkg / "src" / "one" / "__init__.py").write_text("x = 2\n")
    fp2 = _proved.step_fingerprint(record, ctx, "packages/one")
    assert fp2 != fp1

    # Bumping the pinned tool version in toolroom.lock moves the fingerprint.
    (root / "toolroom.lock").write_text(
        'schema = 1\nhosts = []\n\n[tools.ruff]\nversion = "0.16.0"\n'
    )
    fp3 = _proved.step_fingerprint(record, ctx, "packages/one")
    assert fp3 != fp2


def test_sync_mirrors_main_proved_rows_for_offline_desk_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`fetch_store_lines` mirrors `proved/main/*` so a desk reads them offline."""
    from livery.workshop import _sync

    _, (ci_clone, desk_clone) = _bare_and_clones(tmp_path, count=2)
    assert (
        _proved.write_observations(
            ci_clone,
            [_obs("lint.ruff", "packages/a", _proved.GREEN, run="901")],
            base="main",
            leg="check-ubuntu-latest-3.14",
            store=_ci_store(ci_clone),
        )
        == ""
    )
    assert (
        _proved.write_observations(
            ci_clone,
            [_obs("lint.ruff", "packages/a", _proved.GREEN, run="902")],
            base="feat-branch",
            leg="check-ubuntu-latest-3.14",
            store=_ci_store(ci_clone),
        )
        == ""
    )
    desk_store = git.StateStore(
        desk_clone,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )
    monkeypatch.setattr("livery.workshop._sync.state_store", lambda root: desk_store)
    monkeypatch.setattr(
        "livery.workshop._ci_context.state_store", lambda root: desk_store
    )
    lines = _sync.fetch_store_lines(desk_clone)
    assert any("mirrored" in line for line in lines), lines

    with git.fetched_snapshot(desk_store):
        rows, why = _proved.read_unit_rows(
            desk_clone,
            base="main",
            leg="check-ubuntu-latest-3.14",
            store=desk_store,
        )
        assert why == "" and len(rows) == 1
        assert rows[0].unit == "lint.ruff@packages/a"
        # Feature branch proved refs are NOT mirrored by sync.
        branch_rows, branch_why = _proved.read_unit_rows(
            desk_clone,
            base="feat-branch",
            leg="check-ubuntu-latest-3.14",
            store=desk_store,
        )
        assert branch_rows == () and "outside the mirror" in branch_why


def test_proved_helpers_platform_keys_and_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover platform detection, leg keys, invalid verdict, and merge fallbacks."""
    with pytest.raises(ValueError, match="is not one of"):
        _obs("lint.ruff", ".", "bogus")

    p_ci = _proved.current_platform(
        "check-ubuntu-latest-3.14",
        {"RUNNER_OS": "Linux", "ImageOS": "ubuntu24", "ImageVersion": "20261201.1"},
    )
    assert p_ci.os == "Linux" and p_ci.image == "ubuntu24:20261201.1"
    p_ver = _proved.current_platform("", {"ImageVersion": "1.2.3"})
    assert p_ver.image == "1.2.3"
    p_leg = _proved.current_platform("check-macos-latest-3.14", {})
    assert p_leg.os == "macos-latest"

    pr_run = RunContext(
        "github",
        "1",
        "pull_request",
        "refs/pull/42/merge",
        head_ref="feat/my-branch",
        leg="check-windows-latest-3.14-2of4",
    )
    assert _proved.leg_base(pr_run) == "feat-my-branch"
    assert _proved.leg_key(pr_run) == "check-windows-latest-3-14"
    push_feat = RunContext("github", "2", "push", "refs/heads/topic/x")
    assert _proved.leg_base(push_feat) == "topic-x"
    assert _proved.leg_key(push_feat)

    assert _proved.merge_unit_files(
        {"a.json": "not-json", "b.json": "[]"},
        {"a.json": '{"ok": true}', "b.json": '{"ok": true}'},
    ) == {"a.json": '{"ok": true}', "b.json": '{"ok": true}'}

    assert _proved.write_observations(tmp_path, [], base="main", leg="u") == ""

    _, (clone,) = _bare_and_clones(tmp_path, count=1)
    monkeypatch.setattr(
        "livery.workshop._ci_context.state_store", lambda root: _ci_store(root)
    )
    monkeypatch.setattr(
        "livery.workshop._triggers.check_legs",
        lambda root: ("check-ubuntu-latest-3.14",),
    )
    keys = _proved.current_keys(clone)
    assert keys is not None and ("main", "check-ubuntu-latest-3-14") in keys
    monkeypatch.setattr(
        "livery.workshop._triggers.check_legs",
        lambda root: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert _proved.current_keys(clone) is None


def test_fingerprint_covers_inputs_options_and_missing_lock(tmp_path: Path) -> None:
    """Fingerprint reads declared inputs, options, and handles missing lock files."""
    from livery.workshop._influence import InputEntry, Inputs
    from livery.workshop._steps import Option

    root = tmp_path / "ws"
    pkg = root / "packages" / "one"
    (pkg / "src" / "one").mkdir(parents=True)
    (pkg / "src" / "one" / "mod.py").write_text("x = 1\n")
    (pkg / "workshop.toml").write_text(
        'name = "acme-one"\n\n[phases.lint.acme]\nstrict = true\n'
    )
    (root / "workshop.toml").write_text("[workspace]\n")
    (root / "docs").mkdir()
    (root / "docs" / "index.md").write_text("# hi\n")
    (root / "toolroom.lock").write_text("{bad")
    _git(root, "init", "-q")

    opt = Option("strict", "bool", False, "strict mode")
    record = StepRecord(
        "acme",
        "lint",
        lambda ctx: None,
        scope=PACKAGE,
        options=(opt,),
        inputs=Inputs(
            reads=(
                InputEntry(category="source", suffixes=(".py",)),
                InputEntry(channel="contract"),
            ),
            widens=(InputEntry(set="graph"),),
        ),
    )
    packages = discover_packages(root)
    ctx = PhaseContext(root=root, packages=packages)
    cache = _proved.FingerprintContext.for_root(root, packages)
    assert cache.tool_version("ruff") == "unlocked"
    assert cache.digest("nonexistent.txt") == "missing"
    assert cache.channel_of_path("workshop.toml") == "contract"
    assert "graph" in cache.sets_of_path("workshop.toml")
    fp_strict = _proved.step_fingerprint(record, ctx, "packages/one", cache=cache)
    (pkg / "workshop.toml").write_text(
        'name = "acme-one"\n\n[phases.lint.acme]\nstrict = false\n'
    )
    packages2 = discover_packages(root)
    ctx2 = PhaseContext(root=root, packages=packages2)
    fp_relaxed = _proved.step_fingerprint(record, ctx2, "packages/one")
    assert fp_strict != fp_relaxed


def test_dir_listing_digest_ignores_ephemeral_build_and_astro_dirs(
    tmp_path: Path,
) -> None:
    """Ephemeral build and gitignored output dirs never shift the listing digest."""
    (tmp_path / ".gitignore").write_text(
        "# comment\n!keep/\ndist/\npackages/**/.astro/\n.docs-preview/\n*.tmp/\n",
        encoding="utf-8",
    )
    site = tmp_path / "packages" / "website"
    site.mkdir(parents=True)
    (site / "package.json").write_text("{}\n", encoding="utf-8")

    before = _proved.dir_listing_digest(tmp_path, "packages/website")
    for ephemeral in (
        ".astro",
        ".docs-preview",
        "dist",
        "node_modules",
        "site",
        "build",
    ):
        (site / ephemeral).mkdir()
        (site / ephemeral / "artifact.js").write_text("x\n", encoding="utf-8")

    assert _proved.dir_listing_digest(tmp_path, "packages/website") == before

    # A real source file or directory still invalidates the digest.
    (site / "src").mkdir()
    assert _proved.dir_listing_digest(tmp_path, "packages/website") != before


def test_flaky_failing_units_fails_closed_before_matching_flagged_flaky(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """flaky_failing_units refuses non-flaky, mixed, empty, and unreadable stores."""
    from livery.workshop import flaky_failing_units

    # Refusals FIRST: empty SHA, non-git root, empty store, non-flaky failure.
    assert flaky_failing_units(tmp_path, "") == ()
    assert flaky_failing_units(tmp_path, "a" * 40, branch="feat/x") == ()

    _, (clone,) = _bare_and_clones(tmp_path, count=1)
    store = _ci_store(clone)
    leg = "check-ubuntu-latest-3-14"
    sha_fail = "2" * 40
    sha_mixed = "3" * 40
    sha_flaky_same = "4" * 40
    sha_flaky_cross = "5" * 40
    sha_item = "6" * 40

    # Empty store (no proved refs yet) -> fails closed.
    assert (
        flaky_failing_units(clone, sha_fail, branch="feat/non-flaky", store=store) == ()
    )

    # Non-flaky red observation (only red seen for this fingerprint) -> fails closed.
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "test.pytest",
                    "packages/one",
                    _proved.RED,
                    fp="b" * 64,
                    sha=sha_fail,
                    branch="feat/non-flaky",
                )
            ],
            base="feat/non-flaky",
            leg=leg,
            store=store,
        )
        == ""
    )
    assert (
        flaky_failing_units(clone, sha_fail, branch="feat/non-flaky", store=store) == ()
    )

    # Mixed failure: one flaky + one non-flaky unit on the same SHA -> fails closed.
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "test.pytest",
                    "packages/flaky",
                    _proved.GREEN,
                    fp="c" * 64,
                    run="200",
                    sha="9" * 40,
                    branch="feat/mixed",
                    when="2026-12-03T10:00:00Z",
                ),
                _obs(
                    "test.pytest",
                    "packages/flaky",
                    _proved.RED,
                    fp="c" * 64,
                    run="201",
                    sha=sha_mixed,
                    branch="feat/mixed",
                    when="2026-12-03T10:01:00Z",
                ),
                _obs(
                    "lint.ruff",
                    "packages/flaky",
                    _proved.RED,
                    fp="d" * 64,
                    run="201",
                    sha=sha_mixed,
                    branch="feat/mixed",
                    when="2026-12-03T10:01:00Z",
                ),
            ],
            base="feat/mixed",
            leg=leg,
            store=store,
        )
        == ""
    )
    assert flaky_failing_units(clone, sha_mixed, branch="feat/mixed", store=store) == ()

    # Same-ref flaky failure: green and red under same fingerprint -> returns unit.
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "test.pytest",
                    "packages/one",
                    _proved.GREEN,
                    fp="e" * 64,
                    run="300",
                    sha="8" * 40,
                    branch="feat/flaky-same",
                    when="2026-12-03T10:00:00Z",
                ),
                _obs(
                    "test.pytest",
                    "packages/one",
                    _proved.RED,
                    fp="e" * 64,
                    run="301",
                    sha=sha_flaky_same,
                    branch="feat/flaky-same",
                    when="2026-12-03T10:01:00Z",
                ),
            ],
            base="feat/flaky-same",
            leg=leg,
            store=store,
        )
        == ""
    )
    assert flaky_failing_units(
        clone, sha_flaky_same, branch="feat/flaky-same", store=store
    ) == ("test.pytest@packages/one",)
    # Also resolves when branch is omitted (scans all proved refs).
    assert flaky_failing_units(clone, sha_flaky_same, store=store) == (
        "test.pytest@packages/one",
    )

    # Cross-ref flaky: main holds green+red for fp, branch records red on head_sha.
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "test.pytest",
                    "packages/two",
                    _proved.GREEN,
                    fp="f" * 64,
                    run="400",
                    sha="7" * 40,
                    branch="main",
                    when="2026-12-03T09:00:00Z",
                ),
                _obs(
                    "test.pytest",
                    "packages/two",
                    _proved.RED,
                    fp="f" * 64,
                    run="401",
                    sha="7" * 40,
                    branch="main",
                    when="2026-12-03T09:05:00Z",
                ),
            ],
            base="main",
            leg=leg,
            store=store,
        )
        == ""
    )
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "test.pytest",
                    "packages/two",
                    _proved.RED,
                    fp="f" * 64,
                    run="402",
                    sha=sha_flaky_cross,
                    branch="feat/flaky-cross",
                    when="2026-12-03T10:05:00Z",
                ),
            ],
            base="feat/flaky-cross",
            leg=leg,
            store=store,
        )
        == ""
    )
    assert flaky_failing_units(
        clone, sha_flaky_cross, branch="feat/flaky-cross", store=store
    ) == ("test.pytest@packages/two",)

    # Item-level flaky failure subsumes enclosing package-level red row with new fp.
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "test.pytest",
                    "packages/three/tests/test_flaky.py",
                    _proved.GREEN,
                    fp="1" * 64,
                    run="500",
                    sha="7" * 40,
                    branch="main",
                    when="2026-12-03T09:00:00Z",
                ),
                _obs(
                    "test.pytest",
                    "packages/three/tests/test_flaky.py",
                    _proved.RED,
                    fp="1" * 64,
                    run="501",
                    sha="7" * 40,
                    branch="main",
                    when="2026-12-03T09:05:00Z",
                ),
            ],
            base="main",
            leg=leg,
            store=store,
        )
        == ""
    )
    assert (
        _proved.write_observations(
            clone,
            [
                _obs(
                    "test.pytest",
                    "packages/three/tests/test_flaky.py",
                    _proved.RED,
                    fp="1" * 64,
                    run="502",
                    sha=sha_item,
                    branch="feat/item-flaky",
                    when="2026-12-03T10:05:00Z",
                ),
                _obs(
                    "test.pytest",
                    "packages/three",
                    _proved.RED,
                    fp="9" * 64,
                    run="502",
                    sha=sha_item,
                    branch="feat/item-flaky",
                    when="2026-12-03T10:05:01Z",
                ),
            ],
            base="feat/item-flaky",
            leg=leg,
            store=store,
        )
        == ""
    )
    assert flaky_failing_units(
        clone, sha_item, branch="feat/item-flaky", store=store
    ) == ("test.pytest@packages/three/tests/test_flaky.py",)

    # Store read failure fails closed cleanly.
    with monkeypatch.context() as mp:
        mp.setattr(git.Keyed, "listed", lambda *_a, **_kw: None)
        assert (
            flaky_failing_units(
                clone, sha_flaky_same, branch="feat/flaky-same", store=store
            )
            == ()
        )
        assert flaky_failing_units(clone, sha_flaky_same, store=store) == ()

    with monkeypatch.context() as mp:
        mp.setattr(
            git.Series,
            "rows",
            lambda *_a, **_kw: git.Rows(rows=(), failed=True, reason="offline"),
        )
        assert (
            flaky_failing_units(
                clone, sha_flaky_same, branch="feat/flaky-same", store=store
            )
            == ()
        )


def test_base_proved_accepts_proved_tree_covering_all_check_legs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`base_proved` returns True when `TREES` proves `origin/<base>:` across legs."""
    from livery.workshop._proved import base_proved, stamp_proved_tree

    origin = tmp_path / "origin.git"
    origin.mkdir()
    git.run(origin, "init", "--bare")
    root = tmp_path / "repo"
    root.mkdir()
    git.run(root, "init", "-b", "main")
    git.run(root, "config", "user.name", "Test")
    git.run(root, "config", "user.email", "test@example.com")
    git.run(root, "remote", "add", "origin", str(origin))
    (root / "file.txt").write_text("v1\n", encoding="utf-8")
    git.run(root, "add", "file.txt")
    git.run(root, "commit", "-m", "init")
    git.run(root, "push", "-u", "origin", "main")
    sha = git.head_sha(root)
    tree_id = git.run(root, "rev-parse", f"{sha}:").strip()

    store = _ci_store(root)
    legs = ("check (ubuntu-latest, 3.14)", "check (macos-latest, 3.14)")
    monkeypatch.setattr("livery.workshop._triggers.check_legs", lambda _r: legs)

    # Unproved tree -> False.
    assert base_proved(root, "main", store=store) == (False, "")

    # Partially proved tree (only one of two legs) -> False.
    assert (
        stamp_proved_tree(
            root,
            tree_id=tree_id,
            branch="feat-pr",
            run_id="10",
            sha=sha,
            legs=(legs[0],),
            store=store,
        )
        == ""
    )
    assert base_proved(root, "main", store=store) == (False, "")

    # Fully proved tree across every check leg -> True (main-check = "never" contract).
    assert (
        stamp_proved_tree(
            root,
            tree_id=tree_id,
            branch="feat-pr",
            run_id="11",
            sha=sha,
            legs=legs,
            store=store,
        )
        == ""
    )
    assert base_proved(root, "main", store=store) == (True, "")


def test_flaky_unit_on_member_branch_is_never_skipped_on_batch_run(
    tmp_path: Path,
) -> None:
    """Flaky units/items on any member branch are never skipped on a batch run."""
    import hashlib

    from livery.workshop import (
        BatchProvenance,
        flaky_failing_units,
        write_batch_provenance,
    )
    from livery.workshop._ci_context import RunContext
    from livery.workshop._footprint import ItemReadSet
    from livery.workshop._proved import shadow_select_items

    _, clones = _bare_and_clones(tmp_path, 1)
    clone = clones[0]
    store = _ci_store(clone)
    leg = "check-ubuntu-latest-3-14"
    plat = _proved.Platform(
        os="ubuntu-latest", image="ubuntu24:20261201", python="3.14.6"
    )
    other_image = _proved.Platform(
        os="ubuntu-latest", image="ubuntu24:20261209", python="3.14.6"
    )

    test_file = clone / "packages/alpha/tests/test_flaky.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_flaky(): assert True\n", encoding="utf-8")
    rel = "packages/alpha/tests/test_flaky.py"
    rs = ItemReadSet(files={rel: hashlib.sha256(test_file.read_bytes()).hexdigest()})
    item_fp = rs.fingerprint()
    unit_fp = "a" * 64
    cross_fp = "b" * 64
    img_fp = "c" * 64

    batch_branch = "livery-queue/batch-flaky01"
    prov = BatchProvenance(
        batch_id="flaky01",
        branch=batch_branch,
        base_sha="1" * 40,
        members=(10, 11),
        member_bases=("feat/pr-a", "feat/pr-b"),
    )
    assert write_batch_provenance(clone, prov, store=store) == ""

    # Member A: unit_fp green+red (flaky), img_fp green on other image, item green.
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="lint.ruff",
                    target="packages/alpha",
                    verdict=_proved.GREEN,
                    fingerprint=unit_fp,
                    platform=plat,
                    run="101",
                    sha="2" * 40,
                    branch="feat/pr-a",
                    when="2026-12-08T10:00:00Z",
                ),
                _proved.Observation(
                    step="lint.ruff",
                    target="packages/alpha",
                    verdict=_proved.RED,
                    fingerprint=unit_fp,
                    platform=plat,
                    run="102",
                    sha="2" * 40,
                    branch="feat/pr-a",
                    when="2026-12-08T10:05:00Z",
                ),
                _proved.Observation(
                    step="lint.ruff",
                    target="packages/gamma",
                    verdict=_proved.GREEN,
                    fingerprint=img_fp,
                    platform=other_image,
                    run="101",
                    sha="2" * 40,
                    branch="feat/pr-a",
                    when="2026-12-08T10:00:00Z",
                ),
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.GREEN,
                    fingerprint=item_fp,
                    platform=plat,
                    run="101",
                    sha="2" * 40,
                    branch="feat/pr-a",
                    when="2026-12-08T10:00:00Z",
                    read_set=rs,
                ),
            ],
            base="feat/pr-a",
            leg=leg,
            store=store,
        )
        == ""
    )

    # Main: cross_fp green. Member B: cross_fp red, item red (cross-branch flake!).
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="lint.ruff",
                    target="packages/beta",
                    verdict=_proved.GREEN,
                    fingerprint=cross_fp,
                    platform=plat,
                    run="100",
                    sha="1" * 40,
                    branch="main",
                    when="2026-12-08T09:00:00Z",
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=store,
        )
        == ""
    )
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="lint.ruff",
                    target="packages/beta",
                    verdict=_proved.RED,
                    fingerprint=cross_fp,
                    platform=plat,
                    run="103",
                    sha="3" * 40,
                    branch="feat/pr-b",
                    when="2026-12-08T10:10:00Z",
                ),
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.RED,
                    fingerprint=item_fp,
                    platform=plat,
                    run="103",
                    sha="3" * 40,
                    branch="feat/pr-b",
                    when="2026-12-08T10:10:00Z",
                    read_set=rs,
                ),
            ],
            base="feat/pr-b",
            leg=leg,
            store=store,
        )
        == ""
    )

    batch_sha = "4" * 40
    batch_run = RunContext(
        forge="github",
        run_id="200",
        event="push",
        ref=f"refs/heads/{batch_branch}",
        head_sha=batch_sha,
        leg="check-ubuntu-latest-3.14",
    )

    # Step-level lookup auto-resolves member_bases from BatchProvenance.
    rows, why = _proved.lookup_proved_rows(
        clone, run=batch_run, platform=plat, store=store
    )
    assert why == ""
    ok_flaky, reason_flaky = _proved.is_proved_from_rows(
        rows.get("lint.ruff@packages/alpha", ()), unit_fp, plat, exact_image=True
    )
    assert (ok_flaky, reason_flaky) == (False, "flaky")

    ok_cross, reason_cross = _proved.is_proved_from_rows(
        rows.get("lint.ruff@packages/beta", ()), cross_fp, plat, exact_image=True
    )
    assert (ok_cross, reason_cross) == (False, "flaky")

    # Exact platform matching still holds across loaded member bases.
    ok_img, reason_img = _proved.is_proved_from_rows(
        rows.get("lint.ruff@packages/gamma", ()), img_fp, plat, exact_image=True
    )
    assert (ok_img, reason_img) == (False, "platform differs")

    # Item-level lookup refuses to skip an item that was green on PR A and red on PR B.
    selection, sel_why = shadow_select_items(
        clone,
        [rel],
        step="test.pytest",
        run=batch_run,
        store=store,
        exact_image=True,
        platform=plat,
    )
    assert sel_why == ""
    assert selection.selected == (rel,)
    assert selection.skipped == ()
    assert selection.reasons[rel] == "flaky"

    # flaky_failing_units counts member PR proofs toward flaky detection on the batch.
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.RED,
                    fingerprint=item_fp,
                    platform=plat,
                    run="200",
                    sha=batch_sha,
                    branch=batch_branch,
                    when="2026-12-08T10:20:00Z",
                    read_set=rs,
                ),
            ],
            base=batch_branch,
            leg=leg,
            store=store,
        )
        == ""
    )
    assert flaky_failing_units(clone, batch_sha, branch=batch_branch, store=store) == (
        f"test.pytest@{rel}",
    )
    # Explicit extra_bases works too even without BatchProvenance lookup.
    assert (
        flaky_failing_units(
            clone,
            batch_sha,
            branch="livery-queue/batch-other",
            extra_bases=("feat/pr-a",),
            store=store,
        )
        == ()
    )
    assert flaky_failing_units(
        clone,
        batch_sha,
        branch=batch_branch,
        extra_bases=("feat/pr-a",),
        store=store,
    ) == (f"test.pytest@{rel}",)


def test_batch_provenance_and_proved_tree_backwards_compatibility(
    tmp_path: Path,
) -> None:
    """BatchProvenance round-trips and legacy ProvedTree rows default to direct."""
    from livery.workshop import (
        BatchProvenance,
        ProvedTree,
        read_batch_provenance,
        write_batch_provenance,
    )

    _, clones = _bare_and_clones(tmp_path, 1)
    clone = clones[0]
    store = _ci_store(clone)

    # Refusal on missing required fields.
    assert write_batch_provenance(
        clone,
        BatchProvenance(batch_id="", branch="livery-queue/batch-x", base_sha="a" * 40),
        store=store,
    )
    assert write_batch_provenance(
        clone, BatchProvenance(batch_id="x", branch="", base_sha="a" * 40), store=store
    )

    prov = BatchProvenance(
        batch_id="deadbeef1234",
        branch="livery-queue/batch-deadbeef1234",
        base_sha="a" * 40,
        members=(101, 102),
        member_bases=("feat/one", "feat/two"),
        parent_batch="livery-queue/batch-parent00",
        extra_bases=("livery-queue/train-0",),
        expected_trees=("1" * 40, "2" * 40),
    )
    assert write_batch_provenance(clone, prov, store=store) == ""
    assert prov.parent_base == "livery-queue-batch-parent00"
    assert prov.lookup_bases() == (
        "feat-one",
        "feat-two",
        "livery-queue-batch-parent00",
        "livery-queue-train-0",
    )

    # Lookup works via full ref, short branch, or slugged branch.
    for query in (
        "refs/heads/livery-queue/batch-deadbeef1234",
        "livery-queue/batch-deadbeef1234",
        "livery-queue-batch-deadbeef1234",
    ):
        found, why = read_batch_provenance(clone, query, store=store)
        assert why == ""
        assert found is not None
        assert found.batch_id == prov.batch_id
        assert found.members == (101, 102)
        assert found.expected_trees == ("1" * 40, "2" * 40)

    missing, missing_why = read_batch_provenance(
        clone, "livery-queue/batch-absent", store=store
    )
    assert (missing, missing_why) == (None, "")

    # Legacy ProvedTree row without kind/batch_tree parses as direct.
    legacy = ProvedTree.from_dict(
        {
            "tree": "9" * 40,
            "branch": "feat-old",
            "run": "10",
            "sha": "8" * 40,
            "legs": ["check-ubuntu-latest-3.14"],
        }
    )
    assert legacy is not None
    assert legacy.kind == "direct"
    assert legacy.batch_tree == ""

    # Malformed kind is rejected cleanly.
    assert (
        ProvedTree.from_dict(
            {
                "tree": "9" * 40,
                "branch": "feat-old",
                "run": "10",
                "sha": "8" * 40,
                "legs": ["check-ubuntu-latest-3.14"],
                "kind": "unknown-kind",
            }
        )
        is None
    )


def test_write_batch_provenance_writes_outside_ci_like_queue_state(
    tmp_path: Path,
) -> None:
    """Desk / operator ``fm queue.tick`` runs must persist batch provenance too."""
    from dataclasses import replace

    from livery.workshop import (
        BatchProvenance,
        read_batch_provenance,
        write_batch_provenance,
    )
    from livery.workshop._proved import QUEUE_BATCHES

    assert QUEUE_BATCHES.ci_only is False
    _, clones = _bare_and_clones(tmp_path, 1)
    clone = clones[0]
    desk_store = replace(_ci_store(clone), in_ci=False)
    prov = BatchProvenance(
        batch_id="desk12345678",
        branch="livery-queue/batch-desk12345678",
        base_sha="1" * 40,
        members=(1, 2),
        member_bases=("feat/a", "feat/b"),
        extra_bases=("livery-queue/batch-upstream0000",),
        expected_trees=("2" * 40, "3" * 40),
    )
    assert write_batch_provenance(clone, prov, store=desk_store) == ""
    found, why = read_batch_provenance(
        clone, "livery-queue/batch-desk12345678", store=desk_store
    )
    assert why == ""
    assert found is not None
    assert found.extra_bases == ("livery-queue/batch-upstream0000",)


def test_relpath_normalisation_preserves_dotfiles_and_strips_dot_slash(
    tmp_path: Path,
) -> None:
    """Workspace file listing, git diffs, and lock closures preserve leading dots."""
    repo = tmp_path / "repo"
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / "packages" / "foo").mkdir(parents=True)
    (repo / ".coveragerc").write_text("[run]\n", encoding="utf-8")
    (repo / ".coverage").write_text("ephemeral\n", encoding="utf-8")
    (repo / ".coverage.worker1").write_text("ephemeral\n", encoding="utf-8")
    (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    (repo / ".github" / "workflows" / "ci.yml").write_text(
        "name: ci\n", encoding="utf-8"
    )
    (repo / "packages" / "foo" / "mod.py").write_text("x = 1\n", encoding="utf-8")

    git.run(repo, "init", "-b", "main")
    git.run(repo, "config", "user.name", "Test")
    git.run(repo, "config", "user.email", "test@example.com")
    git.run(repo, "add", ".")
    git.run(repo, "commit", "-m", "init")
    base_sha = git.head_sha(repo)

    listed = _proved._workspace_nonignored_files(repo)
    assert ".coveragerc" in listed
    assert ".coverage" not in listed
    assert ".coverage.worker1" not in listed
    assert ".gitignore" in listed
    assert ".github/workflows/ci.yml" in listed
    assert "packages/foo/mod.py" in listed

    (repo / ".coveragerc").write_text("[run]\nbranch = true\n", encoding="utf-8")
    (repo / ".github" / "workflows" / "ci.yml").write_text(
        "name: ci2\n", encoding="utf-8"
    )
    git.run(repo, "add", ".")
    git.run(repo, "commit", "-m", "edit dotfiles")
    changed = _proved._changed_since_sha(repo, base_sha)
    assert changed == (".coveragerc", ".github/workflows/ci.yml")

    members, _ = locked_closures(
        {
            "package": [
                {
                    "name": "dotpkg",
                    "version": "0.1.0",
                    "source": {"editable": "./.pkg"},
                },
                {
                    "name": "foopkg",
                    "version": "0.1.0",
                    "source": {"editable": "././packages/foo"},
                },
                {"name": "rootpkg", "version": "0.1.0", "source": {"editable": "."}},
            ]
        }
    )
    assert set(members) == {".pkg", "packages/foo", ""}
    assert clean_relpath("/.coveragerc") == ".coveragerc"
    assert clean_relpath(".\\packages\\foo") == "packages/foo"
    assert clean_relpath("./.") == ""


def test_lodge_runner_os_family_and_static_promotion_to_main(tmp_path: Path) -> None:
    """Self-hosted runner labels resolve os_family and promote static rows to main."""
    assert _proved.Platform("gitea28-macos-arm64-01", "", "3.14").os_family == "macos"
    assert _proved.Platform("gitlab18-linux-x64-01", "", "3.14").os_family == "linux"


def test_platform_runtimes_generalization_and_v1_compat(tmp_path: Path) -> None:
    """Platform keys on (os, image, runtimes) while staying v1-compatible."""
    v1_dict = {"os": "ubuntu-latest", "image": "u24:1", "python": "3.14.6"}
    p_v1 = _proved.Platform.from_dict(v1_dict)
    assert p_v1.python == "3.14.6"
    assert p_v1.python_minor == "3.14"
    assert p_v1.runtimes == (("python", "3.14.6"),)
    assert p_v1.to_dict() == v1_dict

    p_bun_1 = _proved.Platform("ubuntu-latest", "u24:1", runtimes=(("bun", "1.3.2"),))
    p_bun_2 = _proved.Platform("ubuntu-latest", "u24:2", runtimes=(("bun", "1.3.9"),))
    p_node = _proved.Platform("ubuntu-latest", "u24:1", runtimes=(("node", "22.1.0"),))
    assert p_bun_1.python == ""
    assert p_bun_1.runtime_version("bun") == "1.3.2"
    assert p_bun_1.runtime_minor("bun") == "1.3"
    assert p_bun_1.matches(p_bun_2, exact_image=False)
    assert not p_bun_1.matches(p_bun_2, exact_image=True)
    assert not p_bun_1.matches(p_node, exact_image=False)
    assert _proved.Platform.from_dict(p_bun_1.to_dict()) == p_bun_1

    p_poly = _proved.Platform.from_dict(
        {
            "os": "ubuntu-latest",
            "image": "u24:1",
            "runtimes": [["rust", "1.97.1"], ["python", "3.14.2"]],
        }
    )
    assert p_poly.runtimes == (("python", "3.14.2"), ("rust", "1.97.1"))
    assert p_poly.to_dict()["runtimes"] == {"python": "3.14.2", "rust": "1.97.1"}
    assert _proved.Platform.from_dict(p_poly.to_dict()) == p_poly
    assert _proved.Platform("corp-windows-arm64-02", "", "3.14").os_family == "windows"
    assert _proved.Platform("freebsd-14", "", "3.14").os_family == "freebsd-14"

    origin = tmp_path / "origin.git"
    git.run(tmp_path, "init", "--bare", str(origin))
    work = tmp_path / "work"
    work.mkdir()
    (work / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n', encoding="utf-8"
    )
    git.run(work, "init", "-b", "main")
    git.run(work, "config", "user.name", "Test")
    git.run(work, "config", "user.email", "test@example.com")
    git.run(work, "remote", "add", "origin", str(origin))
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "origin", "main")
    tree_id = _proved.head_tree_id(work)
    store = git.StateStore(
        root=work,
        in_ci=True,
        identity=("fm", "fm@fm.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
        prog="fm",
    )
    assert (
        _proved.FAMILY.at("feat-a", "test-ubuntu-latest-3-14").put(
            store,
            {"test-pytest---.json": {"unit": "test.pytest@.", "verdict": "green"}},
            message="seed test",
        )
        == ""
    )
    assert (
        _proved.FAMILY.at("feat-a", "base").put(
            store,
            {"lint-ruff---.json": {"unit": "lint.ruff@.", "verdict": "green"}},
            message="seed base",
        )
        == ""
    )
    pt = _proved.ProvedTree(
        tree=tree_id,
        sha=git.head_sha(work),
        branch="feat/a",
        run="42",
        legs=("test-ubuntu-latest-3.14",),
    )
    ok, why = _proved.promote_proved_tree_to_main(
        work,
        pt,
        expected_legs=("test-ubuntu-latest-3.14",),
        store=store,
    )
    assert ok is True and why == ""
    listed = _proved.FAMILY.listed(store)
    assert listed is not None
    assert ("main", "base") in listed
    assert ("main", "test-ubuntu-latest-3-14") in listed


def test_a_locked_tools_version_is_the_same_whatever_the_machine_installed(
    tmp_path: Path,
) -> None:
    import platform

    from livery.strongroom import Digest
    from livery.toolroom import LOCK_FILE, Env, Lock, Locked, ToolReceipt, host_key

    host = host_key(platform.system(), platform.machine())
    other = "windows-x64" if host != "windows-x64" else "linux-x64"

    def checkout(name: str, *, elsewhere: str = "b" * 64) -> Path:
        root = tmp_path / name
        root.mkdir()
        downloads = {
            host: Digest("sha256", "a" * 64),
            other: Digest("sha256", elsewhere),
        }
        Lock(
            hosts=tuple(sorted(downloads)),
            tools={
                "rust": Locked(version="1.0", hosts=downloads),
                "docker": Locked(version="2.0"),
            },
        ).save(root / LOCK_FILE)
        return root

    def install(root: Path, tool: str, version: str, digest: str) -> None:
        env = Env.for_project(root)
        env.write_receipts(
            {
                **env.receipts(),
                tool: ToolReceipt(
                    tool=tool,
                    version=version,
                    host=host,
                    kind="download",
                    mode="path",
                    tool_dir=str(root),
                    paths=(str(root),),
                    digest=digest,
                ),
            },
            host=host,
        )

    # A job that installs no tool and one that installed it agree: a
    # record one of them wrote is found by the other.
    bare, installed = checkout("bare"), checkout("installed")
    install(installed, "rust", "1.0", f"sha256:{'a' * 64}")
    install(installed, "docker", "2.0", f"sha256:{'c' * 64}")
    without = _proved._read_toolroom_versions(bare)
    having = _proved._read_toolroom_versions(installed)
    assert without["rust"].startswith("1.0:")
    assert having["rust"] == without["rust"]
    # The lock pins no download for docker, so its receipt says which one runs.
    assert without["docker"] == "2.0"
    assert having["docker"] == f"2.0:sha256:{'c' * 64}"
    # The same version locked at another download is another build of it.
    moved = _proved._read_toolroom_versions(checkout("moved", elsewhere="d" * 64))
    assert moved["rust"] != without["rust"]
    # A descriptor spells a tool as the versions do, whichever way it is read.
    described = _proved._read_hermetic_tools(installed)[1]
    assert {name: info.token for name, info in described.items()} == having


@pytest.mark.parametrize(
    ("recorded", "current", "same"),
    [
        # The job that plans the tests sets no tool up, so it has no answer.
        ("2.56.1:answered=2.56.1", "2.56.1", True),
        ("2.56.1:answered=2.55.0", "2.56.1", True),
        ("2.56.1", "2.56.1:answered=2.56.1", True),
        # Another host's answer, or one the record never had, is another tool.
        ("2.56.1:answered=2.56.1", "2.56.1:answered=2.55.0", False),
        ("2.56.1", "2.56.1:answered=2.55.0", False),
        # The locked version and the build decide before any answer.
        ("2.55.0:answered=2.56.1", "2.56.1", False),
        ("2.55.0:answered=2.56.1", "2.56.1:answered=2.56.1", False),
        ("1.0:aa", "1.0:bb", False),
        ("1.0:aa:answered=1.0", "1.0:aa", True),
        ("1.0", "", False),
        ("", "1.0", False),
        ("", "", True),
    ],
)
def test_a_host_tools_answer_is_compared_only_by_a_job_that_has_one(
    recorded: str, current: str, same: bool
) -> None:
    from livery.workshop._footprint import same_tool

    assert same_tool(recorded, current) is same

    def descriptor(token: str) -> _proved.HermeticDescriptor:
        return _proved.HermeticDescriptor(
            platform=_proved.Platform("linux", "img", "3.14.1"),
            tools=_proved._read_hermetic_tools(None, tool_versions={"git": token})[1],
        )

    was, now = descriptor(recorded), descriptor(current)
    matched, why = _proved.hermetic_matches(
        was.hermetic_fp,
        now,
        descriptor_loader=lambda _fp: was,
        exact_image=True,
        touched_tools=("git",),
    )
    assert (matched, why) == ((True, "") if same else (False, "tool:git"))
    lines = _proved.diff_hermetic_descriptors(was, now, touched_tools=("git",))
    assert bool(lines) is not same
