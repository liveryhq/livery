"""Tests for batch-aware leg planning and cross-branch proof reuse."""

from __future__ import annotations

import dataclasses
import hashlib
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.workshop import (
    BatchProvenance,
    _plan,
    _proved,
    _steps,
    discover_packages,
    state_store,
    write_batch_provenance,
)
from livery.workshop._footprint import ItemReadSet
from livery.workshop._phases import PhaseContext
from livery.workshop._proved import shadow_select_items
from livery.workshop._steps import PACKAGE, StepRecord, register_step
from livery.workshop_sdk import RunContext
from workshop_plans import legs_of, started
from workshop_seeds import process_seed


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_multi_package_repo(base: Path) -> None:
    """Create a workspace with alpha, beta, gamma packages and workspace tests."""
    bare = base / "origin.git"
    bare.mkdir()
    git.run(bare, "init", "--bare", "-b", "main")

    work = base / "work"
    work.mkdir()
    git.run(work, "init", "-b", "main")
    git.run(work, "config", "user.name", "Test User")
    git.run(work, "config", "user.email", "test@example.com")
    git.run(work, "config", "commit.gpgsign", "false")
    git.run(work, "remote", "add", "origin", str(bare))

    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n\n"
        "[ci]\n"
        'runners = ["ubuntu-latest"]\n'
        'python-versions = ["3.14"]\n'
        "shards = { ubuntu-latest = 4 }\n",
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )

    for name in ("alpha", "beta", "gamma"):
        pkg = work / "packages" / name
        (pkg / "src").mkdir(parents=True)
        (pkg / "tests").mkdir(parents=True)
        (pkg / "workshop.toml").write_text(
            f'name = "demo-{name}"\n[tests]\nselection = "on"\n',
            encoding="utf-8",
        )
        (pkg / "src" / f"{name}.py").write_text(f"VALUE = {name!r}\n", encoding="utf-8")
        (pkg / "tests" / f"test_{name}.py").write_text(
            f"def test_{name}() -> None:\n    assert True\n", encoding="utf-8"
        )

    ws_tests = work / "tests"
    ws_tests.mkdir(parents=True)
    (ws_tests / "test_cross.py").write_text(
        "def test_cross() -> None:\n    assert True\n", encoding="utf-8"
    )

    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")


def _init_multi_package_repo(tmp_path: Path) -> tuple[Path, git.StateStore]:
    """The workspace `_build_multi_package_repo` makes, copied for this test."""
    process_seed("plan-rig", _build_multi_package_repo, tmp_path)
    work = tmp_path / "work"
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


def test_disjoint_member_branches_narrow_batch_run_to_cross_cutting_units_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disjoint member PR proofs narrow a batch run to cross-cutting units & 1 shard."""
    work, store = _init_multi_package_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)

    # Register synthetic package-level and workspace-level judge steps cleanly.
    monkeypatch.setattr(_steps, "_STEPS", dict(_steps._STEPS))
    pkg_step = StepRecord(
        "batch-pkg",
        "lint",
        lambda _ctx: None,
        scope=PACKAGE,
        extensions=("python",),
    )
    cross_step = StepRecord(
        "batch-cross",
        "lint",
        lambda _ctx: None,
    )
    test_step = StepRecord(
        "batch-items",
        "test",
        lambda _ctx: None,
        scope=PACKAGE,
        extensions=("python",),
    )
    register_step(pkg_step)
    register_step(cross_step)
    register_step(test_step)

    # Simulate combined tree main + PR A (alpha) + PR B (beta).
    (work / "packages/alpha/src/alpha.py").write_text(
        "VALUE = 'alpha-pr'\n", encoding="utf-8"
    )
    (work / "packages/beta/src/beta.py").write_text(
        "VALUE = 'beta-pr'\n", encoding="utf-8"
    )

    packages = discover_packages(work)
    ctx = PhaseContext(root=work, packages=packages)
    fp_cache = _proved.FingerprintContext.for_root(work, packages)
    plat = _proved.Platform(os="ubuntu-latest", image="ubuntu24:1", python="3.14.6")
    leg_slug = "test-ubuntu-latest-3-14"
    sha = git.head_sha(work)

    # Compute exact read-sets and step fingerprints on the combined tree.
    alpha_test = "packages/alpha/tests/test_alpha.py"
    beta_test = "packages/beta/tests/test_beta.py"
    gamma_test = "packages/gamma/tests/test_gamma.py"
    cross_test = "tests/test_cross.py"

    alpha_rs = ItemReadSet(
        files={
            "packages/alpha/src/alpha.py": _sha(work / "packages/alpha/src/alpha.py"),
            alpha_test: _sha(work / alpha_test),
        }
    )
    beta_rs = ItemReadSet(
        files={
            "packages/beta/src/beta.py": _sha(work / "packages/beta/src/beta.py"),
            beta_test: _sha(work / beta_test),
        }
    )
    gamma_rs = ItemReadSet(
        files={
            "packages/gamma/src/gamma.py": _sha(work / "packages/gamma/src/gamma.py"),
            gamma_test: _sha(work / gamma_test),
        }
    )

    # main proves untouched gamma (both package unit and item).
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step=pkg_step.name,
                    target="packages/gamma",
                    verdict=_proved.GREEN,
                    fingerprint=_proved.step_fingerprint(
                        pkg_step, ctx, "packages/gamma", cache=fp_cache
                    ),
                    platform=plat,
                    run="100",
                    sha=sha,
                    branch="main",
                ),
                _proved.Observation(
                    step=test_step.name,
                    target="packages/gamma",
                    verdict=_proved.GREEN,
                    fingerprint=_proved.step_fingerprint(
                        test_step, ctx, "packages/gamma", cache=fp_cache
                    ),
                    platform=plat,
                    run="100",
                    sha=sha,
                    branch="main",
                ),
                _proved.Observation(
                    step=test_step.name,
                    target=gamma_test,
                    verdict=_proved.GREEN,
                    fingerprint=gamma_rs.fingerprint(),
                    platform=plat,
                    run="100",
                    sha=sha,
                    branch="main",
                    read_set=gamma_rs,
                ),
            ],
            base=_proved.MAIN,
            leg=leg_slug,
            store=store,
        )
        == ""
    )

    # PR A branch proves alpha.
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step=pkg_step.name,
                    target="packages/alpha",
                    verdict=_proved.GREEN,
                    fingerprint=_proved.step_fingerprint(
                        pkg_step, ctx, "packages/alpha", cache=fp_cache
                    ),
                    platform=plat,
                    run="101",
                    sha=sha,
                    branch="feat/pr-alpha",
                ),
                _proved.Observation(
                    step=test_step.name,
                    target=alpha_test,
                    verdict=_proved.GREEN,
                    fingerprint=alpha_rs.fingerprint(),
                    platform=plat,
                    run="101",
                    sha=sha,
                    branch="feat/pr-alpha",
                    read_set=alpha_rs,
                ),
            ],
            base="feat/pr-alpha",
            leg=leg_slug,
            store=store,
        )
        == ""
    )

    # PR B branch proves beta.
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step=pkg_step.name,
                    target="packages/beta",
                    verdict=_proved.GREEN,
                    fingerprint=_proved.step_fingerprint(
                        pkg_step, ctx, "packages/beta", cache=fp_cache
                    ),
                    platform=plat,
                    run="102",
                    sha=sha,
                    branch="feat/pr-beta",
                ),
                _proved.Observation(
                    step=test_step.name,
                    target=beta_test,
                    verdict=_proved.GREEN,
                    fingerprint=beta_rs.fingerprint(),
                    platform=plat,
                    run="102",
                    sha=sha,
                    branch="feat/pr-beta",
                    read_set=beta_rs,
                ),
            ],
            base="feat/pr-beta",
            leg=leg_slug,
            store=store,
        )
        == ""
    )

    # Write batch provenance manifest for livery-queue/batch-disjoint01.
    batch_branch = "livery-queue/batch-disjoint01"
    assert (
        write_batch_provenance(
            work,
            BatchProvenance(
                batch_id="disjoint01",
                branch=batch_branch,
                base_sha=sha,
                members=(1, 2),
                member_bases=("feat/pr-alpha", "feat/pr-beta"),
            ),
            store=store,
        )
        == ""
    )

    batch_run = RunContext(
        forge="github",
        run_id="300",
        event="push",
        ref=f"refs/heads/{batch_branch}",
        head_sha=sha,
        leg="test-ubuntu-latest-3.14",
    )

    # Prefetch includes queue/batches and both member PR branches.
    prefixes = _plan._prefetch_prefixes(
        ["ubuntu-latest"],
        ["3.14"],
        batch_run,
        extra_bases=("feat/pr-alpha", "feat/pr-beta"),
    )
    assert "queue/batches" in prefixes
    assert f"proved/feat-pr-alpha/{leg_slug}" in prefixes
    assert f"proved/feat-pr-beta/{leg_slug}" in prefixes
    assert f"proved/livery-queue-batch-disjoint01/{leg_slug}" in prefixes
    assert f"proved/main/{leg_slug}" in prefixes

    # Step-level decision skips alpha, beta, and gamma; ONLY cross-cutting unit runs!
    primary, branch_rows, why = _proved.lookup_proved_rows_for_decision(
        work, run=batch_run, platform=plat, store=store
    )
    assert why == ""
    assert branch_rows == {}
    candidates = [
        (pkg_step, "packages/alpha"),
        (pkg_step, "packages/beta"),
        (pkg_step, "packages/gamma"),
        (cross_step, "."),
    ]
    decision = _proved.decide_units(
        ctx,
        candidate_units=candidates,
        primary_rows=primary,
        platform=plat,
        exact_image=True,
        fp_cache=fp_cache,
    )
    assert decision.proved == frozenset(
        {
            f"{pkg_step.name}@packages/alpha",
            f"{pkg_step.name}@packages/beta",
            f"{pkg_step.name}@packages/gamma",
        }
    )
    assert [(rec.name, tgt) for rec, tgt, _ in decision.running] == [
        (cross_step.name, ".")
    ]

    # plan_legs narrows to ONLY the cross-cutting item and shrinks shards 4 -> 1!
    def _fake_discover(
        _root: Path, suites: Any, **_kwargs: Any
    ) -> dict[str, dict[str, tuple[str, ...]]]:
        by_s: dict[str, tuple[str, ...]] = {}
        for suite in suites:
            if suite.path == "packages/alpha":
                by_s[suite.path] = (alpha_test,)
            elif suite.path == "packages/beta":
                by_s[suite.path] = (beta_test,)
            elif suite.path == "packages/gamma":
                by_s[suite.path] = (gamma_test,)
            else:
                by_s[suite.path] = (cross_test,)
        return {test_step.name: by_s}

    monkeypatch.setattr(
        "livery.workshop._sdk_host.discover_step_units_map", _fake_discover
    )
    gh_out = tmp_path / "batch_legs_out.txt"
    _matrix, planned = _plan.plan_ci(
        work,
        run=dataclasses.replace(batch_run, leg=""),
        output=gh_out,
        store=store,
        record=False,
    )
    assert planned == {"test-ubuntu-latest-3.14": 1}
    assert "test" in started(gh_out.read_text("utf-8").splitlines())


def test_overlapping_member_branches_reselect_affected_items_on_batch_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Items in PR B whose read-set touches a file changed by PR A are reselected."""
    work, store = _init_multi_package_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)

    alpha_src = work / "packages/alpha/src/alpha.py"
    beta_src = work / "packages/beta/src/beta.py"
    alpha_test_path = work / "packages/alpha/tests/test_alpha.py"
    beta_pure_path = work / "packages/beta/tests/test_beta_pure.py"
    beta_cross_path = work / "packages/beta/tests/test_beta_cross.py"
    beta_pure_path.write_text("def test_beta_pure() -> None: pass\n", encoding="utf-8")
    beta_cross_path.write_text(
        "def test_beta_cross() -> None: pass\n", encoding="utf-8"
    )

    # Digest of alpha.py on main (before PR A's edit).
    alpha_main_digest = _sha(alpha_src)

    # PR B edited beta.py while seeing alpha.py at main's digest.
    beta_src.write_text("VALUE = 'beta-pr-b'\n", encoding="utf-8")
    beta_pr_digest = _sha(beta_src)
    rs_beta_pure = ItemReadSet(
        files={
            "packages/beta/src/beta.py": beta_pr_digest,
            "packages/beta/tests/test_beta_pure.py": _sha(beta_pure_path),
        }
    )
    rs_beta_cross = ItemReadSet(
        files={
            "packages/beta/src/beta.py": beta_pr_digest,
            "packages/alpha/src/alpha.py": alpha_main_digest,
            "packages/beta/tests/test_beta_cross.py": _sha(beta_cross_path),
        }
    )

    # Now apply PR A's edit to alpha.py -> combined tree main + A + B!
    alpha_src.write_text("VALUE = 'alpha-pr-a-changed'\n", encoding="utf-8")
    rs_alpha = ItemReadSet(
        files={
            "packages/alpha/src/alpha.py": _sha(alpha_src),
            "packages/alpha/tests/test_alpha.py": _sha(alpha_test_path),
        }
    )

    plat = _proved.Platform(os="ubuntu-latest", image="ubuntu24:1", python="3.14.6")
    leg_slug = "test-ubuntu-latest-3-14"
    sha = git.head_sha(work)

    # Record PR A's proof on feat/pr-a.
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="packages/alpha/tests/test_alpha.py",
                    verdict=_proved.GREEN,
                    fingerprint=rs_alpha.fingerprint(),
                    platform=plat,
                    run="201",
                    sha=sha,
                    branch="feat/pr-a",
                    read_set=rs_alpha,
                ),
            ],
            base="feat/pr-a",
            leg=leg_slug,
            store=store,
        )
        == ""
    )

    # Record PR B's proofs (both pure and cross-reading) on feat/pr-b.
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="packages/beta/tests/test_beta_pure.py",
                    verdict=_proved.GREEN,
                    fingerprint=rs_beta_pure.fingerprint(),
                    platform=plat,
                    run="202",
                    sha=sha,
                    branch="feat/pr-b",
                    read_set=rs_beta_pure,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target="packages/beta/tests/test_beta_cross.py",
                    verdict=_proved.GREEN,
                    fingerprint=rs_beta_cross.fingerprint(),
                    platform=plat,
                    run="202",
                    sha=sha,
                    branch="feat/pr-b",
                    read_set=rs_beta_cross,
                ),
            ],
            base="feat/pr-b",
            leg=leg_slug,
            store=store,
        )
        == ""
    )

    batch_branch = "livery-queue/batch-overlap01"
    assert (
        write_batch_provenance(
            work,
            BatchProvenance(
                batch_id="overlap01",
                branch=batch_branch,
                base_sha=sha,
                members=(10, 11),
                member_bases=("feat/pr-a", "feat/pr-b"),
            ),
            store=store,
        )
        == ""
    )

    batch_run = RunContext(
        forge="github",
        run_id="301",
        event="push",
        ref=f"refs/heads/{batch_branch}",
        head_sha=sha,
        leg="test-ubuntu-latest-3.14",
    )

    items = [
        "packages/alpha/tests/test_alpha.py",
        "packages/beta/tests/test_beta_pure.py",
        "packages/beta/tests/test_beta_cross.py",
    ]
    selection, why = shadow_select_items(
        work,
        items,
        step="test.pytest",
        run=batch_run,
        store=store,
        exact_image=True,
        platform=plat,
    )
    assert why == ""
    assert selection.skipped == (
        "packages/alpha/tests/test_alpha.py",
        "packages/beta/tests/test_beta_pure.py",
    )
    assert selection.selected == ("packages/beta/tests/test_beta_cross.py",)
    assert (
        selection.reasons["packages/beta/tests/test_beta_cross.py"]
        == "packages/alpha/src/alpha.py"
    )


def test_plan_legs_schedules_missing_required_parts_and_prefetches_proved_parts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Green verdicts missing a required part are scheduled once in RunPlan."""
    work, store = _init_multi_package_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    sha = git.head_sha(work)
    leg = "test-ubuntu-latest-3.14"
    leg_slug = git.slug(leg)
    pr_run = RunContext(
        forge="github",
        run_id="401",
        event="pull_request",
        ref="refs/pull/4/merge",
        head_sha=sha,
        base_ref="main",
        head_ref="feat/extra",
        pull_request=4,
    )

    prefixes = _plan._prefetch_prefixes(
        ["ubuntu-latest"],
        ["3.14"],
        pr_run,
        extra_part_namespaces=("ext-parts",),
    )
    assert f"proved-parts/ext-parts/main/{leg_slug}" in prefixes
    assert f"proved-parts/ext-parts/feat-extra/{leg_slug}" in prefixes

    all_items = tuple(f"packages/alpha/tests/test_{i}.py" for i in range(8))

    monkeypatch.setattr(
        "livery.workshop._sdk_host.discover_step_units_map",
        lambda _r, suites, **_kw: {
            "test.pytest": {
                s.path: all_items for s in suites if s.path == "packages/alpha"
            }
        },
    )
    # Seed green proved rows for all 8 items, but the required part for item 0 only.
    from livery.workshop._proved_backend import GitProvedBackend, PartEnvelope

    plat = _proved.Platform(os="Linux", image="20261201.1", python="3.14.3")
    observations: list[_proved.Observation] = []
    for it in all_items:
        it_path = work / it
        it_path.parent.mkdir(parents=True, exist_ok=True)
        it_path.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        rs = _proved.ItemReadSet(
            files={it: hashlib.sha256(it_path.read_bytes()).hexdigest()}
        )
        observations.append(
            _proved.Observation(
                step="test.pytest",
                target=it,
                verdict=_proved.GREEN,
                fingerprint=rs.fingerprint(),
                platform=plat,
                run="400",
                sha=sha,
                branch="main",
                trigger="merge",
                read_set=rs,
            )
        )
    backend = GitProvedBackend(work, store=store)
    assert backend.write_observations(observations, base="main", leg=leg) == ""
    assert (
        backend.put_parts(
            "coverage",
            [
                PartEnvelope(
                    namespace="coverage",
                    unit=all_items[0],
                    key=observations[0].fingerprint,
                    payload={"parts": []},
                )
            ],
            base="main",
            leg=leg,
        )
        == ""
    )

    monkeypatch.setattr(
        _proved,
        "active_required_part_namespaces",
        lambda _r, **_kw: {
            "coverage": (
                frozenset({"pytest"}),
                frozenset(git.slug(it) for it in all_items),
            )
        },
    )
    monkeypatch.setattr(
        _plan,
        "active_required_part_namespaces",
        lambda _r, **_kw: {
            "coverage": (
                frozenset({"pytest"}),
                frozenset(git.slug(it) for it in all_items),
            )
        },
    )
    from livery.workshop import _steps as _st

    saved_steps = _st.snapshot()
    try:
        _st.register_step(
            _st.StepRecord(
                "pytest",
                "test",
                lambda _ctx: None,
                scope=_st.UNIT,
                units=lambda _s: all_items,
                extension="pytest",
                extensions=("python",),
            )
        )
        monkeypatch.setattr(
            _plan,
            "read_durations",
            lambda *_a, **_kw: (dict.fromkeys(all_items, 60.0), 0.0, ("r1.json",), ""),
        )

        _matrix, planned = _plan.plan_ci(
            work,
            run=pr_run,
            store=store,
            record=False,
        )
        out = capsys.readouterr().out
        assert planned == {leg: 4}
        assert "7 of 8 item(s) selected -> 4 of 4 shard(s)" in out
    finally:
        _st.restore(saved_steps)


def test_balance_readings_reads_tail_only_via_only_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_balance_readings filters SERIES.rows via only= instead of parsing all rows."""
    import json

    from livery.workshop import _balance, _metrics

    work, store = _init_multi_package_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)

    def _row_json(run_id: int, *, full_green: bool) -> str:
        return json.dumps(
            {
                "schema": _metrics.SCHEMA,
                "run": str(run_id),
                "verdict": "green" if full_green else "red",
                "jobs": {
                    "test (ubuntu-latest, 3.14)": {
                        "conclusion": "success" if full_green else "failure",
                        "scope": {
                            "scope": "full" if full_green else "affected",
                            "leg": "test-ubuntu-latest-3.14",
                            "packages": [],
                        },
                        "steps": [
                            {"name": "Setup", "ms": 20_000.0},
                            {"name": "Check", "ms": 100_000.0},
                        ],
                        "task_steps": {
                            "check/lint.ruff": 5_000.0,
                            "check/test.pytest": 80_000.0,
                        },
                        "packages": {
                            "alpha": {"tests_ms": 160_000.0, "tests": 10},
                        },
                    }
                },
            }
        )

    # 80 full green rows: _balance_readings must read at most _BALANCE_TAIL_BATCH (50).
    files = {
        _metrics.run_file(str(i)): _row_json(i, full_green=True) for i in range(1, 81)
    }
    assert git.put(store, _metrics.SERIES.ref, files, message="metrics seed") == ""

    read_counts: list[int] = []
    orig_rows = git.Series.rows

    def _spy_rows(self: git.Series, s: git.StateStore, *, only: Any = None) -> Any:
        if self is _metrics.SERIES:
            assert only is not None, "_balance_readings must pass an only= filter"
        res = orig_rows(self, s, only=only)
        if self is _metrics.SERIES:
            read_counts.append(len(res.rows))
        return res

    monkeypatch.setattr(git.Series, "rows", _spy_rows)
    got = _plan._balance_readings(
        work, store=store, platforms=[("ubuntu-latest", "3.14")]
    )
    # First call lists names (0 blobs parsed), second reads only the newest tail batch.
    assert read_counts == [0, _plan._BALANCE_TAIL_BATCH]
    full_expected = {
        (r.os, r.python): r
        for r in _balance.readings(
            [row.data for row in orig_rows(_metrics.SERIES, store).rows]
        )
    }
    assert got == full_expected

    # Widening fallback: 60 newest rows are narrowed/red; rows 1..15 are full green.
    sparse_files = {
        _metrics.run_file(str(i)): _row_json(i, full_green=(i <= 15))
        for i in range(1, 76)
    }
    assert git.put(store, _metrics.SERIES.ref, sparse_files, message="sparse") == ""
    read_counts.clear()
    widened = _plan._balance_readings(
        work, store=store, platforms=[("ubuntu-latest", "3.14")]
    )
    assert ("ubuntu-latest", "3.14") in widened
    assert widened[("ubuntu-latest", "3.14")].seen == _balance.ROWS_READ
    assert read_counts[0] == 0 and read_counts[1] == _plan._BALANCE_TAIL_BATCH


def test_plan_legs_clamps_matrix_to_256_jobs_and_refuses_base_overflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """plan_legs refuses >256 base legs and proportionally clamps excess shards."""
    from livery.footman import Failed
    from livery.workshop._shard import read_shard_plan

    # Refusal first: (runner x python) itself exceeds 256.
    too_many_runners = [f"r-{i:03d}" for i in range(65)]
    with pytest.raises(Failed, match="256"):
        _plan._clamp_matrix_shards(
            too_many_runners,
            ["3.11", "3.12", "3.13", "3.14"],
            {},
        )

    # Proportional clamping preserves >=1 shard per leg and hits <=256 exactly.
    runners = [f"runner-{i:02d}" for i in range(40)]
    versions = ["3.13", "3.14"]
    raw_counts = {
        (r, v): (8 if i < 20 else 2) for i, r in enumerate(runners) for v in versions
    }
    assert sum(raw_counts.values()) == 400
    clamped, changes = _plan._clamp_matrix_shards(runners, versions, raw_counts)
    assert sum(clamped.values()) == _plan.MAX_GITHUB_MATRIX_JOBS
    assert all(count >= 1 for count in clamped.values())
    assert all(clamped[k] <= raw_counts[k] for k in raw_counts)
    assert changes

    # End-to-end plan_legs: clamps matrix and persists clamped counts to plan/<run_id>.
    work, store = _init_multi_package_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    runner_list = [f"r-{i:02d}" for i in range(32)]
    shards_toml = ", ".join(f'"{r}" = 6' for r in runner_list)
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n\n"
        "[ci]\n"
        f"runners = {runner_list!r}\n".replace("'", '"')
        + 'python-versions = ["3.13", "3.14"]\n'
        + "shards-max = 6\n"
        + f"shards = {{ {shards_toml} }}\n",
        encoding="utf-8",
    )
    sha = git.head_sha(work)
    push_run = RunContext(
        forge="github",
        run_id="9001",
        event="push",
        ref="refs/heads/main",
        head_sha=sha,
    )
    out_file = tmp_path / "github_output"
    listings: list[Path] = []
    list_files = git.ls_files

    def counted(root: Path, *args: Any, **kwargs: Any) -> Any:
        listings.append(root)
        return list_files(root, *args, **kwargs)

    monkeypatch.setattr(git, "ls_files", counted)
    matrix, planned = _plan.plan_ci(
        work,
        run=push_run,
        output=out_file,
        store=store,
        record=True,
    )
    # Sixty-four legs of one tree share its listing.
    assert len(listings) <= 2
    printed = capsys.readouterr().out
    room = _plan.MAX_GITHUB_MATRIX_JOBS - len(legs_of(matrix, "base"))
    assert room < _plan.MAX_GITHUB_MATRIX_JOBS
    clamped_line = f"clamped test matrix from 384 to {room} job(s) (limit {room})"
    assert clamped_line in printed
    assert len(matrix["include"]) == _plan.MAX_GITHUB_MATRIX_JOBS
    assert sum(planned.values()) == room
    assert all(count >= 1 for count in planned.values())

    recorded_plan, plan_why = read_shard_plan(work, "9001", store=store)
    assert plan_why == ""
    assert recorded_plan == planned


def test_plan_ci_starts_base_legs_alone_for_a_notes_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A notes/-only PR whose units are the same everywhere starts base legs alone."""
    from livery.workshop._plan import _ChangeClassification
    from livery.workshop._shard import read_planned_jobs

    work, store = _init_multi_package_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        'extensions = ["docs"]\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        "affected-legs = true\n",
        encoding="utf-8",
    )
    git.run(work, "add", "workshop.toml")
    git.run(work, "commit", "-m", "chore: configure affected-legs")

    git.create_branch(work, "docs/notes-only")
    (work / "notes").mkdir(exist_ok=True)
    (work / "notes" / "plan.md").write_text("# Plan\n\nSee [alpha](../README.md).\n")
    git.run(work, "add", "notes/plan.md")
    git.run(work, "commit", "-m", "docs: add plan note")

    monkeypatch.setattr(
        _plan,
        "_classify_changes",
        lambda *_a, **_kw: _ChangeClassification(
            "platform-neutral",
            skip_check=False,
            skip_docs=True,
            single_runner=True,
            reason="platform-neutral unit(s) only: lint.doclinks",
            skip_test=True,
        ),
    )

    pr_run = RunContext(
        forge="github",
        run_id="92353",
        event="pull_request",
        ref="refs/pull/2353/merge",
        head_sha=git.head_sha(work),
        base_ref="main",
        head_ref="docs/notes-only",
    )
    out_file = tmp_path / "gh_out_notes"
    _matrix, planned = _plan.plan_ci(
        work,
        run=pr_run,
        output=out_file,
        store=store,
        record=True,
    )
    printed = capsys.readouterr().out
    expected = (
        "base-only PR (platform-neutral unit(s) only: lint.doclinks);"
        " skipping test legs and the docs"
    )
    assert expected in printed
    assert planned == {}
    assert started(out_file.read_text("utf-8").splitlines()) == {"base"}
    assert read_planned_jobs(work, "92353") == (("base",), "")


# --- Phase 2 acceptance regression tests ------------------------------------


def test_plan_run_empty_affected_set_returns_nothing(tmp_path: Path) -> None:
    """Empty changed_paths=() and notes-only diff both plan scope='nothing'."""
    from livery.workshop import _graph, _plan

    work, store = _init_multi_package_repo(tmp_path)
    graph = _graph.build_repository_graph(work)
    tree = _proved.head_tree_id(work)
    run = RunContext(
        forge="github",
        run_id="p2-empty-1",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_sha=git.head_sha(work),
        base_ref="main",
        head_ref="feat/empty",
    )

    for paths in ((), ("notes/plan.md",)):
        plan = _plan.plan_run(
            graph,
            tree,
            store,
            _plan.RunPolicy(
                platform_neutral_mode="primary",
                use_proved=True,
                use_diff_narrowing=True,
                changed_paths=paths,
            ),
            root=work,
            run=run,
            trigger="pull-request",
        )
        assert plan.scope == "nothing", paths
        assert plan.skip_check is True, paths
        assert plan.base == (), paths
        assert plan.legs == {}, paths
        assert plan.jobs == (), paths


def test_platform_pinned_package_honored_without_affected_legs(tmp_path: Path) -> None:
    """[ci] runners pins PR/main push and audit even when affected-legs = false."""
    from livery.workshop import _ci_generate, _graph, _plan
    from livery.workshop._triggers import Trigger

    work, store = _init_multi_package_repo(tmp_path)
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n\n"
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n'
        "affected-legs = false\n",
        encoding="utf-8",
    )
    for name in ("alpha", "beta", "gamma"):
        (work / "packages" / name / "workshop.toml").write_text(
            f'name = "demo-{name}"\n[ci]\nrunners = ["ubuntu-latest"]\n',
            encoding="utf-8",
        )
    # Remove root workspace tests so only the pinned packages target runners.
    (work / "tests" / "test_cross.py").unlink()
    (work / "tests").rmdir()
    git.run(work, "add", "-A")
    git.run(work, "commit", "-m", "chore: pin all packages to ubuntu-latest")

    graph = _graph.build_repository_graph(work)
    tree = _proved.head_tree_id(work)
    for event, ref, trigger in (
        ("pull_request", "refs/pull/2/merge", "pull-request"),
        ("push", "refs/heads/main", "push"),
    ):
        run = RunContext(
            forge="github",
            run_id=f"p2-pin-{event}",
            event=event,
            ref=ref,
            head_sha=git.head_sha(work),
            base_ref="main",
            head_ref="feat/pin",
        )
        plan = _plan.plan_run(
            graph,
            tree,
            store,
            _plan.RunPolicy(
                platform_neutral_mode="primary",
                use_proved=True,
                use_diff_narrowing=False,
            ),
            root=work,
            run=run,
            trigger=trigger,
        )
        assert [lp.runner for lp in plan.legs.values()] == ["ubuntu-latest"]

    audit_spec = _ci_generate._compile_audit_workflow(
        {
            "root": work,
            "default_branch": "main",
            "runners": ["ubuntu-latest", "macos-latest", "windows-latest"],
            "python_versions": ["3.14"],
            "gate_pythons": ["3.14"],
        },
        "fm",
        Trigger("audit", "audit.yml", ("schedule",), cron="0 3 * * *"),
        host_kind="github-actions",
    )
    rendered = "\n".join(str(j.matrix) for j in audit_spec.jobs if j.matrix)
    assert "ubuntu-latest" in rendered
    assert "macos-latest" not in rendered
    assert "windows-latest" not in rendered


def test_platform_neutral_package_primary_vs_audit_all_without_affected_legs(
    tmp_path: Path,
) -> None:
    """platform-neutral = true runs 1 primary runner on PR/main, all on audit."""
    from livery.workshop import _graph, _plan

    work, store = _init_multi_package_repo(tmp_path)
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n\n"
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n'
        "affected-legs = false\n",
        encoding="utf-8",
    )
    for name in ("alpha", "beta", "gamma"):
        (work / "packages" / name / "workshop.toml").write_text(
            f'name = "demo-{name}"\n[ci]\nplatform-neutral = true\n',
            encoding="utf-8",
        )
    (work / "tests" / "test_cross.py").unlink()
    (work / "tests").rmdir()
    git.run(work, "add", "-A")
    git.run(work, "commit", "-m", "chore: mark packages platform-neutral")

    graph = _graph.build_repository_graph(work)
    tree = _proved.head_tree_id(work)
    pr_plan = _plan.plan_run(
        graph,
        tree,
        store,
        _plan.RunPolicy(
            platform_neutral_mode="primary",
            use_proved=True,
            use_diff_narrowing=False,
        ),
        root=work,
        run=RunContext(
            forge="github",
            run_id="p2-pn-pr",
            event="pull_request",
            ref="refs/pull/3/merge",
            head_sha=git.head_sha(work),
        ),
        trigger="pull-request",
    )
    main_plan = _plan.plan_run(
        graph,
        tree,
        store,
        _plan.RunPolicy(
            platform_neutral_mode="primary",
            use_proved=True,
            use_diff_narrowing=False,
        ),
        root=work,
        run=RunContext(
            forge="github",
            run_id="p2-pn-main",
            event="push",
            ref="refs/heads/main",
            head_sha=git.head_sha(work),
        ),
        trigger="push",
    )
    audit_plan = _plan.plan_run(
        graph,
        tree,
        store,
        _plan.RunPolicy(
            platform_neutral_mode="all",
            use_proved=False,
            use_diff_narrowing=False,
        ),
        root=work,
        run=RunContext(
            forge="github",
            run_id="p2-pn-audit",
            event="schedule",
            ref="refs/heads/main",
            head_sha=git.head_sha(work),
        ),
        trigger="audit",
    )
    assert [lp.runner for lp in pr_plan.legs.values()] == ["ubuntu-latest"]
    assert [lp.runner for lp in main_plan.legs.values()] == ["ubuntu-latest"]
    assert sorted(lp.runner for lp in audit_plan.legs.values()) == [
        "macos-latest",
        "ubuntu-latest",
        "windows-latest",
    ]


def test_monotonic_union_footprint_woken_unit_survives_pinned_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A footprint-woken unit stays in LegPlan.packages and out of skip_units."""
    from livery.workshop import _graph, _plan

    work, store = _init_multi_package_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n\n"
        "[ci]\n"
        'runners = ["ubuntu-latest"]\n'
        'python-versions = ["3.14"]\n'
        "shards = { ubuntu-latest = 2 }\n"
        "affected-legs = true\n",
        encoding="utf-8",
    )
    (work / "docs").mkdir(exist_ok=True)
    (work / "docs" / "shared.md").write_text("v1\n", encoding="utf-8")
    git.run(work, "add", "-A")
    git.run(work, "commit", "-m", "docs: add shared fixture")
    base_sha = git.head_sha(work)

    # Record a proved green unit for beta and an item observation on docs/shared.md.
    saved = _steps.snapshot()
    try:
        step_rec = StepRecord(
            "pytest",
            "test",
            lambda _ctx: None,
            scope=PACKAGE,
            extensions=(_steps.BASE_EXTENSION,),
        )
        _steps.register_step(step_rec)
        packages = discover_packages(work)
        ctx = PhaseContext(root=work, packages=packages, trigger="pull-request")
        beta_fp = _proved.step_fingerprint(step_rec, ctx, "packages/beta")
        obs = (
            _proved.Observation(
                step="test.pytest",
                target="packages/beta",
                verdict=_proved.GREEN,
                fingerprint=beta_fp,
                platform=_proved.Platform(os="ubuntu-latest", image="", python="3.14"),
                run="10",
                sha=base_sha,
                branch="main",
            ),
            _proved.Observation(
                step="test.pytest",
                target="packages/beta/tests/test_beta.py",
                verdict=_proved.GREEN,
                fingerprint="fp-beta-item",
                platform=_proved.Platform(os="ubuntu-latest", image="", python="3.14"),
                run="10",
                sha=base_sha,
                branch="main",
                read_set=ItemReadSet(files={"docs/shared.md": "old-digest"}),
            ),
        )
        assert (
            _proved.write_observations(
                work,
                obs,
                base=_proved.MAIN,
                leg="test-ubuntu-latest-3.14",
                store=store,
            )
            == ""
        )

        # Modify docs/shared.md -> footprint wakes packages/beta/tests/test_beta.py.
        (work / "docs" / "shared.md").write_text("v2\n", encoding="utf-8")
        git.run(work, "add", "docs/shared.md")
        git.run(work, "commit", "-m", "docs: update shared fixture")

        graph = _graph.build_repository_graph(work)
        tree = _proved.head_tree_id(work)
        plan = _plan.plan_run(
            graph,
            tree,
            store,
            _plan.RunPolicy(
                platform_neutral_mode="primary",
                use_proved=True,
                use_diff_narrowing=True,
                changed_paths=("docs/shared.md",),
                before_ref=base_sha,
            ),
            root=work,
            run=RunContext(
                forge="github",
                run_id="p2-mono",
                event="pull_request",
                ref="refs/pull/4/merge",
                head_sha=git.head_sha(work),
                base_ref="main",
            ),
            trigger="pull-request",
        )
        lp = plan.legs["test-ubuntu-latest-3.14"]
        assert "packages/beta" in lp.packages
        assert _proved.unit_id("test.pytest", "packages/beta") not in lp.skip_units
    finally:
        _steps.restore(saved)


def test_a_suite_skipped_whole_keeps_the_keys_of_its_proved_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan names a skipped suite's proved keys and selects none of its items.

    Coverage refuses an item recorded as skipped without the key of its proved
    row. An item with no valid row gets no key, and the plan leaves it skipped.
    """
    from livery.workshop import _graph

    work, store = _init_multi_package_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    contract = work / "workshop.toml"
    contract.write_text(
        contract.read_text(encoding="utf-8") + "affected-legs = true\n",
        encoding="utf-8",
    )
    git.run(work, "commit", "-am", "chore: narrow the legs")
    sha = git.head_sha(work)
    platform = _proved.Platform(os="ubuntu-latest", image="", python="3.14")
    items = {
        name: f"packages/{name}/tests/test_{name}.py"
        for name in ("alpha", "beta", "gamma")
    }
    proved = ItemReadSet(files={items["beta"]: _sha(work / items["beta"])})
    stale = ItemReadSet(files={items["gamma"]: "0" * 64})
    monkeypatch.setattr(
        "livery.workshop._sdk_host.discover_step_units_map",
        lambda _root, suites, **_kw: {
            "test.pytest": {
                suite.path: (items[Path(suite.path).name],)
                for suite in suites
                if Path(suite.path).name in items
            }
        },
    )
    monkeypatch.setattr(
        "livery.workshop._composition.extension_set", lambda _package: ("demo",)
    )
    saved = _steps.snapshot()
    try:
        step = StepRecord(
            "pytest", "test", lambda _ctx: None, scope=PACKAGE, extensions=("demo",)
        )
        register_step(step)
        assert (
            _proved.write_observations(
                work,
                [
                    _proved.Observation(
                        step=step.name,
                        target=items[name],
                        verdict=_proved.GREEN,
                        fingerprint=read_set.fingerprint(),
                        platform=platform,
                        run="10",
                        sha=sha,
                        branch="main",
                        read_set=read_set,
                    )
                    for name, read_set in (("beta", proved), ("gamma", stale))
                ],
                base=_proved.MAIN,
                leg="test-ubuntu-latest-3.14",
                store=store,
            )
            == ""
        )
        changed = "packages/alpha/src/alpha.py"
        (work / changed).write_text("VALUE = 2\n", encoding="utf-8")
        git.run(work, "commit", "-am", "feat: move alpha")
        plan = _plan.plan_run(
            _graph.build_repository_graph(work),
            _proved.head_tree_id(work),
            store,
            _plan.RunPolicy(
                platform_neutral_mode="primary",
                use_proved=True,
                use_diff_narrowing=True,
                changed_paths=(changed,),
                before_ref=sha,
            ),
            root=work,
            run=RunContext(
                forge="github",
                run_id="11",
                event="pull_request",
                ref="refs/pull/4/merge",
                head_sha=git.head_sha(work),
                base_ref="main",
            ),
            trigger="pull-request",
        )
    finally:
        _steps.restore(saved)
    leg = plan.legs["test-ubuntu-latest-3.14"]
    assert leg.packages == ("packages/alpha",)
    assert _proved.unit_id(step.name, "packages/beta") in leg.skip_units
    assert _proved.unit_id(step.name, "packages/gamma") in leg.skip_units
    assert leg.selected_items == {step.name: (items["alpha"],)}
    assert leg.skipped_fingerprints == {
        step.name: {items["beta"]: proved.fingerprint()}
    }
    # The leg's lookups: alpha's item had no row, beta's was found.
    assert leg.lookups.bases == (git.slug("refs/pull/4/merge"), "main")
    assert leg.lookups.misses == {items["alpha"]: ("no row", "")}
    assert list(leg.lookups.hits) == [items["beta"]]
    assert not leg.lookups.hits[items["beta"]].superseded
    assert _plan.LegPlan.from_dict(leg.to_dict()) == leg


def test_shard_consumes_run_plan_without_refetching_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_quality._run_check reads RunPlan without re-fetching proved rows."""
    from livery.workshop import _plan, _quality, _shard

    work, _store = _init_multi_package_repo(tmp_path)
    tree = _proved.head_tree_id(work)
    run = RunContext(
        forge="github",
        run_id="p2-shard-1",
        event="pull_request",
        ref="refs/pull/5/merge",
        head_sha=git.head_sha(work),
        leg="test-ubuntu-latest-3.14",
    )
    leg_plan = _plan.LegPlan(
        leg="test-ubuntu-latest-3.14",
        runner="ubuntu-latest",
        version="3.14",
        shards=1,
        scope="affected",
        packages=("packages/alpha",),
        skip_units=(),
        selected_items={"test.pytest": ("packages/alpha/tests/test_alpha.py",)},
        skipped_fingerprints={"test.pytest": {}},
        durations={"packages/alpha/tests/test_alpha.py": 1.2},
        duration_head=0.0,
        duration_rows=("row-1",),
        durations_loaded=True,
    )
    run_plan = _plan.RunPlan(
        tree=tree,
        run_id="p2-shard-1",
        scope="affected",
        tier="affected",
        reason="",
        skip_check=False,
        skip_docs=True,
        legs={"test-ubuntu-latest-3.14": leg_plan},
        shards={"test-ubuntu-latest-3.14": 1},
    )
    _plan.write_run_plan(work, run_plan)

    def _forbid(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("shard must not re-fetch")

    monkeypatch.setattr(_proved, "lookup_proved_rows_for_decision", _forbid)
    monkeypatch.setattr(_proved, "shadow_select_items", _forbid)
    monkeypatch.setattr(_proved, "active_escaped_packages", _forbid)
    monkeypatch.setattr(_shard, "read_durations", _forbid)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: run)
    monkeypatch.setattr(_quality, "workspace_root", lambda: work)

    # _quality._run_check executes from RunPlan without lookup_proved_rows.
    ran: list[str] = []
    monkeypatch.setattr(_quality, "walk", lambda _ctx, **_kw: ran.append("walked"))
    _quality._run_check(False, False, "", trigger="pull-request", role="test")
    assert ran == ["walked"]


def test_unified_plan_run_proved_main_push_and_audit(tmp_path: Path) -> None:
    """Proved main push runs 0 legs; unproved PR/main runs 1 primary; audit runs all."""
    from livery.workshop import _graph, _plan

    work, store = _init_multi_package_repo(tmp_path)
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n\n"
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest"]\n'
        'python-versions = ["3.14"]\n'
        'main-check = "if-unproved"\n'
        "affected-legs = false\n",
        encoding="utf-8",
    )
    for name in ("alpha", "beta", "gamma"):
        (work / "packages" / name / "workshop.toml").write_text(
            f'name = "demo-{name}"\n[ci]\nplatform-neutral = true\n',
            encoding="utf-8",
        )
    (work / "tests" / "test_cross.py").unlink()
    (work / "tests").rmdir()
    git.run(work, "add", "-A")
    git.run(work, "commit", "-m", "chore: unified main/audit test")
    tree = _proved.head_tree_id(work)
    graph = _graph.build_repository_graph(work)

    # Unproved main push: 1 primary runner.
    unproved = _plan.plan_run(
        graph,
        tree,
        store,
        _plan.RunPolicy(
            platform_neutral_mode="primary",
            use_proved=True,
            use_diff_narrowing=False,
            main_check="if-unproved",
        ),
        root=work,
        run=RunContext(
            forge="github",
            run_id="p2-u-1",
            event="push",
            ref="refs/heads/main",
            head_sha=git.head_sha(work),
        ),
        trigger="push",
    )
    assert [lp.runner for lp in unproved.legs.values()] == ["ubuntu-latest"]

    # Stamp proved tree for all expected legs -> proved main push runs 0 legs.
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree,
            branch="feat/ok",
            run_id="100",
            sha=git.head_sha(work),
            legs=_plan.main_expected_legs(work),
            store=store,
        )
        == ""
    )
    proved_main = _plan.plan_run(
        graph,
        tree,
        store,
        _plan.RunPolicy(
            platform_neutral_mode="primary",
            use_proved=True,
            use_diff_narrowing=False,
            main_check="if-unproved",
        ),
        root=work,
        run=RunContext(
            forge="github",
            run_id="p2-u-2",
            event="push",
            ref="refs/heads/main",
            head_sha=git.head_sha(work),
        ),
        trigger="push",
    )
    assert proved_main.legs == {}
    assert proved_main.skip_check is True

    # Audit ignores proved stamp and runs all platforms.
    audit = _plan.plan_run(
        graph,
        tree,
        store,
        _plan.RunPolicy(
            platform_neutral_mode="all",
            use_proved=False,
            use_diff_narrowing=False,
        ),
        root=work,
        run=RunContext(
            forge="github",
            run_id="p2-u-3",
            event="schedule",
            ref="refs/heads/main",
            head_sha=git.head_sha(work),
        ),
        trigger="audit",
    )
    assert sorted(lp.runner for lp in audit.legs.values()) == [
        "macos-latest",
        "ubuntu-latest",
    ]


def test_deploy_watch_paths_exclude_test_only_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_destination_watch_paths excludes test-only dependencies via reach(deploy)."""
    from livery.workshop import _ci_generate, _destinations, _graph
    from livery.workshop._destinations import (
        DestinationKindSpec,
        DestinationProviderSpec,
    )
    from livery.workshop._triggers import Trigger

    work = tmp_path / "deploy-ws"
    work.mkdir()
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n\n"
        "[forge]\n"
        'kind = "github"\n'
        'owner = "acme"\n\n'
        "[[destinations.site]]\n"
        'name = "web"\n'
        'path = "packages/web/dist"\n'
        'build-task = "web.build"\n'
        'provider = "test-prov"\n',
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    for name, extra in (
        (
            "web",
            '\n[[depends]]\npath = "packages/runtime"\nkind = "runtime"\n'
            '\n[[depends]]\npath = "packages/testhelper"\nkind = "test"\n',
        ),
        ("runtime", ""),
        ("testhelper", ""),
    ):
        pkg = work / "packages" / name
        (pkg / "src").mkdir(parents=True)
        (pkg / "workshop.toml").write_text(
            f'name = "demo-{name}"\n{extra}',
            encoding="utf-8",
        )
        (pkg / "src" / f"{name}.py").write_text("X = 1\n", encoding="utf-8")

    monkeypatch.setattr(
        _graph, "owner_package_for_build_task", lambda *_a: "packages/web"
    )
    dest_saved = _destinations.snapshot()
    try:
        _destinations.register_destination_kind(
            DestinationKindSpec(kind="site", extension="test-site")
        )
        _destinations.register_destination_provider(
            DestinationProviderSpec(name="test-prov", kind="site")
        )
        paths = _ci_generate._destination_watch_paths(
            work,
            Trigger("deploy-web", "deploy-web.yml", ("push",), destination_name="web"),
            host_kind="github-actions",
        )
        joined = "\n".join(paths)
        assert "packages/web" in joined
        assert "packages/runtime" in joined
        assert "packages/testhelper" not in joined

        (work / "packages" / "web" / "_generated").mkdir()
        (work / "packages" / "web" / "_generated" / "gen.py").write_text("G = 1\n")
        assert "_generated" not in "\n".join(
            _ci_generate._deploy_package_watch_globs(work, "packages/web")
        )
        from livery import git as _git

        _git.run(work, "init", "-q")
        (work / ".gitignore").write_text("ignored_local/\n", encoding="utf-8")
        (work / "packages" / "web" / "ignored_local").mkdir()
        (work / "packages" / "web" / "ignored_local" / "x.py").write_text("X = 1\n")
        git_globs = _ci_generate._deploy_package_watch_globs(work, "packages/web")
        assert "packages/web/src/**" in git_globs
        assert "packages/web/workshop.toml" in git_globs
        assert not any("ignored_local" in g or "_generated" in g for g in git_globs)
        monkeypatch.setattr(
            _git,
            "ls_files",
            lambda *_a, **_kw: (_ for _ in ()).throw(_git.GitError("x")),
        )
        fb_globs = _ci_generate._deploy_package_watch_globs(work, "packages/web")
        assert "packages/web/src/**" in fb_globs
    finally:
        _destinations.restore(dest_saved)


def test_platform_neutral_single_shard_includes_missing_part_tool_subset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-shard platform-neutral PRs include tools for missing-part packages."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python")

    from livery.workshop import _graph, _plan
    from livery.workshop import _steps as _st
    from livery.workshop._phases import PhaseContext

    work, store = _init_multi_package_repo(tmp_path)
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        'extensions = ["python"]\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest"]\n'
        'python-versions = ["3.14"]\n'
        'shards = { "ubuntu-latest" = 2 }\n'
        "affected-legs = true\n",
        encoding="utf-8",
    )
    (work / "packages" / "alpha" / "workshop.toml").write_text(
        'name = "demo-alpha"\n[ci]\nplatform-neutral = true\n',
        encoding="utf-8",
    )
    (work / "packages" / "beta" / "workshop.toml").write_text(
        'name = "demo-beta"\n[toolroom]\nrequires = ["mypy"]\n',
        encoding="utf-8",
    )
    (work / "packages" / "gamma" / "workshop.toml").write_text(
        'name = "demo-gamma"\n[toolroom]\nrequires = ["typos"]\n',
        encoding="utf-8",
    )
    for name in ("alpha", "beta", "gamma"):
        (work / "packages" / name / "pyproject.toml").write_text(
            f'[project]\nname = "demo-{name}"\nversion = "0.1.0"\n', encoding="utf-8"
        )
    (work / "tests" / "test_cross.py").unlink()
    (work / "tests").rmdir()
    git.run(work, "add", "-A")
    git.run(work, "commit", "-m", "chore: configure platform-neutral tool test")

    saved_steps = _st.snapshot()
    try:
        test_rec = _st.StepRecord(
            "pytest",
            "test",
            lambda _ctx: None,
            scope=_st.PACKAGE,
            extension="pytest",
            extensions=("python",),
        )
        _st.register_step(test_rec)
        graph = _graph.build_repository_graph(work)
        leg = "test-ubuntu-latest-3.14"
        plat = _proved.Platform(os="ubuntu-latest", image="", python="3.14")
        ctx = PhaseContext(root=work, packages=graph.packages)
        sha = git.head_sha(work)
        obs = [
            _proved.Observation(
                step="test.pytest",
                target=pkg.path,
                verdict=_proved.GREEN,
                fingerprint=_proved.step_fingerprint(test_rec, ctx, pkg.path),
                platform=plat,
                run="100",
                sha=sha,
                branch="main",
                trigger="merge",
            )
            for pkg in graph.packages
        ]
        assert (
            _proved.write_observations(work, obs, base="main", leg=leg, store=store)
            == ""
        )

        # beta and gamma are proved green, but lack the required "coverage" parts.
        monkeypatch.setattr(
            _proved,
            "active_required_part_namespaces",
            lambda _r, **_kw: {
                "coverage": (
                    frozenset({"pytest"}),
                    frozenset({git.slug("packages/beta"), git.slug("packages/gamma")}),
                )
            },
        )
        monkeypatch.setattr(
            _plan,
            "active_required_part_namespaces",
            lambda _r, **_kw: {
                "coverage": (
                    frozenset({"pytest"}),
                    frozenset({git.slug("packages/beta"), git.slug("packages/gamma")}),
                )
            },
        )

        tree = _proved.head_tree_id(work)
        pr_run = RunContext(
            forge="github",
            run_id="pn-tools-1",
            event="pull_request",
            ref="refs/pull/42/merge",
            head_sha=sha,
            base_ref="main",
            head_ref="feat/alpha-only",
            pull_request=42,
        )
        plan = _plan.plan_run(
            graph,
            tree,
            store,
            _plan.RunPolicy(
                platform_neutral_mode="primary",
                use_proved=True,
                use_diff_narrowing=True,
                changed_paths=("packages/alpha/src/alpha.py",),
            ),
            root=work,
            run=pr_run,
            trigger="pull-request",
        )
        lp = plan.legs["test-ubuntu-latest-3.14"]
        assert plan.tier == "platform-neutral"
        assert lp.shards == 1
        assert "mypy" in lp.sync_tools
        assert "typos" in lp.sync_tools
    finally:
        _st.restore(saved_steps)
