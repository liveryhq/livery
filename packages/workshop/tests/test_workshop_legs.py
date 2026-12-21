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
    ItemReadSet,
    RunContext,
    _legs,
    _proved,
    _steps,
    discover_packages,
    shadow_select_items,
    state_store,
    write_batch_provenance,
)
from livery.workshop._phases import PhaseContext
from livery.workshop._steps import PACKAGE, StepRecord, register_step


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _init_multi_package_repo(tmp_path: Path) -> tuple[Path, git.StateStore]:
    """Create a workspace with alpha, beta, gamma packages and workspace tests."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    git.run(bare, "init", "--bare", "-b", "main")

    work = tmp_path / "work"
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
            f'name = "demo-{name}"\nextensions = []\n[tests]\nselection = "on"\n',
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
    prefixes = _legs._prefetch_prefixes(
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
    from livery.workshop._queries import TEST_ITEMS as _TEST_ITEMS

    def _fake_answer(_root: Path, query: Any) -> dict[str, Any]:
        if query != _TEST_ITEMS:
            return {}

        def _lister(suite: Any) -> tuple[str, ...]:
            if suite.path == "packages/alpha":
                return (alpha_test,)
            if suite.path == "packages/beta":
                return (beta_test,)
            if suite.path == "packages/gamma":
                return (gamma_test,)
            return (cross_test,)

        return {test_step.name: _lister}

    monkeypatch.setattr(_legs, "answer", _fake_answer)
    gh_out = tmp_path / "batch_legs_out.txt"
    _matrix, planned = _legs.plan_ci(
        work,
        run=dataclasses.replace(batch_run, leg=""),
        output=gh_out,
        store=store,
        record=False,
    )
    assert planned == {"test-ubuntu-latest-3.14": 1}
    assert "run_test=true" in gh_out.read_text("utf-8").splitlines()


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


def test_plan_legs_accounts_for_extra_items_and_prefetches_proved_parts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Extra items reported by ci.leg.extra-items prevent shrinking to 1 shard."""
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

    prefixes = _legs._prefetch_prefixes(
        ["ubuntu-latest"],
        ["3.14"],
        pr_run,
        extra_part_namespaces=("ext-parts",),
    )
    assert f"proved-parts/ext-parts/main/{leg_slug}" in prefixes
    assert f"proved-parts/ext-parts/feat-extra/{leg_slug}" in prefixes

    all_items = tuple(f"packages/alpha/tests/test_{i}.py" for i in range(8))

    def _lister(suite: Any) -> tuple[str, ...]:
        return all_items if suite.path == "packages/alpha" else ()

    def _extra_provider(*_args: Any, **_kwargs: Any) -> tuple[str, ...]:
        return all_items[1:]

    def _broken_provider(*_args: Any, **_kwargs: Any) -> tuple[str, ...]:
        raise RuntimeError("transient read error")

    from livery.workshop._queries import LEG_EXTRA_ITEMS as _LEG_EXTRA_ITEMS
    from livery.workshop._queries import TEST_ITEMS as _TEST_ITEMS

    monkeypatch.setattr(
        _legs,
        "answer",
        lambda _r, q: (
            {"test.pytest": _lister}
            if q == _TEST_ITEMS
            else {"ext-parts": _extra_provider, "broken": _broken_provider}
            if q == _LEG_EXTRA_ITEMS
            else {}
        ),
    )
    monkeypatch.setattr(
        _legs,
        "_selected_items_for_leg",
        lambda *_a, **_kw: ((all_items[0],), "", "affected", ("packages/alpha",), {}),
    )
    monkeypatch.setattr(
        _legs,
        "read_durations",
        lambda *_a, **_kw: (dict.fromkeys(all_items, 60.0), "", 1, ""),
    )

    _matrix, planned = _legs.plan_ci(
        work,
        run=pr_run,
        store=store,
        record=False,
    )
    out = capsys.readouterr().out
    assert planned == {leg: 4}
    assert "(+7 extra)" in out
    assert "extra-items provider broken failed (transient read error)" in out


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
    got = _legs._balance_readings(
        work, store=store, platforms=[("ubuntu-latest", "3.14")]
    )
    # First call lists names (0 blobs parsed), second reads only the newest tail batch.
    assert read_counts == [0, _legs._BALANCE_TAIL_BATCH]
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
    widened = _legs._balance_readings(
        work, store=store, platforms=[("ubuntu-latest", "3.14")]
    )
    assert ("ubuntu-latest", "3.14") in widened
    assert widened[("ubuntu-latest", "3.14")].seen == _balance.ROWS_READ
    assert read_counts[0] == 0 and read_counts[1] == _legs._BALANCE_TAIL_BATCH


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
        _legs._clamp_matrix_shards(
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
    clamped, changes = _legs._clamp_matrix_shards(runners, versions, raw_counts)
    assert sum(clamped.values()) == _legs.MAX_GITHUB_MATRIX_JOBS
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
    matrix, planned = _legs.plan_ci(
        work,
        run=push_run,
        output=out_file,
        store=store,
        record=True,
    )
    printed = capsys.readouterr().out
    assert "clamped test matrix from 384 to 256 job(s) (limit 256)" in printed
    assert len(matrix["include"]) == _legs.MAX_GITHUB_MATRIX_JOBS
    assert sum(planned.values()) == _legs.MAX_GITHUB_MATRIX_JOBS
    assert all(count >= 1 for count in planned.values())

    recorded_plan, plan_why = read_shard_plan(work, "9001", store=store)
    assert plan_why == ""
    assert recorded_plan == planned


def test_plan_ci_skips_test_matrix_for_static_only_notes_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A notes/-only PR affecting only static units emits run_test=false."""
    from livery.workshop._graph import PRNarrowing
    from livery.workshop._shard import read_plan_flags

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
        _legs,
        "_pr_narrowing",
        lambda *_a, **_kw: (
            PRNarrowing(
                "platform-neutral",
                skip_check=False,
                skip_docs=True,
                single_runner=True,
                reason="platform-neutral unit(s) only: lint.doclinks",
                skip_test=True,
            ),
            ("notes/plan.md",),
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
    _matrix, planned = _legs.plan_ci(
        work,
        run=pr_run,
        output=out_file,
        store=store,
        record=True,
    )
    printed = capsys.readouterr().out
    expected = (
        "static-only PR (platform-neutral unit(s) only: lint.doclinks);"
        " skipping test and docs"
    )
    assert expected in printed
    assert planned == {}
    out_text = out_file.read_text("utf-8")
    assert "run_static=true\n" in out_text
    assert "run_docs=false\n" in out_text
    assert "run_test=false\n" in out_text
    flags, flags_why = read_plan_flags(work, "92353")
    assert flags_why == ""
    assert flags == (True, False, False)
