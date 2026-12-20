"""Tests for per-leg runner routing and optional-runner coverage union."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from livery import git
from livery.extensions.coverage import _format as cov_format
from livery.extensions.coverage import _leg as cov_leg
from livery.extensions.coverage import _record as cov_record
from livery.extensions.coverage import _union as cov_union
from livery.footman import Failed
from livery.workshop import (
    LegScope,
    RunContext,
    discover_packages,
    state_store,
)
from livery.workshop._shard import write_shard_plan


def _make_routed_repo(tmp_path: Path) -> tuple[Path, git.StateStore]:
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
        'runners = ["linux"]\n'
        'optional-runners = ["linux-gpu"]\n'
        'python-versions = ["3.14"]\n'
        "[ci.platform-runners]\n"
        'linux-gpu = ["self-hosted", "linux", "gpu"]\n',
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    for name, extra in (
        ("core", ""),
        ("cuda", '[ci]\nrunners = ["linux-gpu"]\n'),
    ):
        pkg = work / "packages" / name
        (pkg / "src").mkdir(parents=True)
        (pkg / "tests").mkdir(parents=True)
        (pkg / "workshop.toml").write_text(
            f'name = "demo-{name}"\nextensions = []\n{extra}',
            encoding="utf-8",
        )
        (pkg / "src" / f"{name}.py").write_text(f"VAL = {name!r}\n", encoding="utf-8")
        (pkg / "tests" / f"test_{name}.py").write_text(
            f"def test_{name}() -> None:\n    assert True\n", encoding="utf-8"
        )

    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


def _stored_unit_for(
    work: Path, pkg_path: str, src_file: str, closure: str, run_id: str, sha: str
) -> cov_record.Unit:
    digest = cov_format.digest((work / src_file).read_bytes())
    part = cov_format.Part(
        unit=pkg_path,
        measurer=cov_format.Measurer("pytest"),
        files={
            src_file: cov_format.Entry(
                digest=digest,
                statements=frozenset({1}),
                counts={1: 1},
            )
        },
        contexts=(f"{pkg_path}/tests/test.py::test_one",),
    )
    return cov_leg._stored_unit([part], pkg_path, closure, run_id, sha)


def test_leg_units_and_with_unstored_suites_filter_by_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """leg_units_of, suites_that_ran, and with_unstored_suites scope per leg runner."""
    work, store = _make_routed_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    pkgs = discover_packages(work)

    # Empty leg returns all units.
    assert [u.path for u in cov_leg.leg_units_of(work, pkgs, leg="")] == [
        "packages/core",
        "packages/cuda",
    ]
    # check-linux-3.14 gets core only; check-linux-gpu-3.14 gets cuda only.
    assert [
        u.path for u in cov_leg.leg_units_of(work, pkgs, leg="check-linux-3.14")
    ] == ["packages/core"]
    assert [
        u.path for u in cov_leg.leg_units_of(work, pkgs, leg="check-linux-gpu-3.14")
    ] == ["packages/cuda"]

    # suites_that_ran respects marker.leg for both full and affected scopes.
    assert [
        u.path
        for u in cov_leg.suites_that_ran(
            LegScope("full", (), leg="check-linux-gpu-3.14"), work, pkgs
        )
    ] == ["packages/cuda"]
    assert [
        u.path
        for u in cov_leg.suites_that_ran(
            LegScope(
                "affected", ("packages/core", "packages/cuda"), leg="check-linux-3.14"
            ),
            work,
            pkgs,
        )
    ] == ["packages/core"]

    # with_unstored_suites on check-linux-gpu-3.14 never asks for packages/core.
    gpu_run = RunContext(
        "github", "10", "pull_request", "refs/pull/1/merge", leg="check-linux-gpu-3.14"
    )
    cuda_pkg = next(p for p in pkgs if p.path == "packages/cuda")
    assert cov_leg.with_unstored_suites(work, gpu_run, pkgs, (cuda_pkg,)) == (cuda_pkg,)


def _write_run_leg_coverage(
    work: Path,
    run: RunContext,
    *,
    leg: str,
    scope: str,
    packages: tuple[str, ...],
    units: dict[str, cov_record.Unit],
) -> None:
    payload = {
        "schema": 1,
        "leg": leg,
        "scope": scope,
        "packages": list(packages),
        "run": run.run_id,
        "forge": run.forge,
        "units": {
            path: cov_record.unit_fields(unit) for path, unit in sorted(units.items())
        },
        "facts": cov_record.units_facts(units.values()),
    }
    leg_dir = work / ".workshop" / "run-legs" / git.slug(leg)
    leg_dir.mkdir(parents=True, exist_ok=True)
    (leg_dir / cov_record.RUN_FILE).write_text(json.dumps(payload), encoding="utf-8")


def test_combine_union_with_disjoint_optional_runner_and_absent_carry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """combine_union merges disjoint linux + linux-gpu legs and carries absent legs."""
    work, store = _make_routed_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    pkgs = discover_packages(work)
    sha = git.head_sha(work)
    keys = cov_record.unit_keys(work, pkgs, pkgs)

    # 1. Run with BOTH check-linux-3.14 (core) and check-linux-gpu-3.14 (cuda) planned.
    main_run = RunContext("github", "100", "push", "refs/heads/main", sha)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: main_run)
    assert (
        write_shard_plan(
            work,
            "100",
            {"check-linux-3.14": 1, "check-linux-gpu-3.14": 1},
            store=store,
        )
        == ""
    )

    core_unit = _stored_unit_for(
        work,
        "packages/core",
        "packages/core/src/core.py",
        keys["packages/core"],
        "100",
        sha,
    )
    cuda_unit = _stored_unit_for(
        work,
        "packages/cuda",
        "packages/cuda/src/cuda.py",
        keys["packages/cuda"],
        "100",
        sha,
    )
    _write_run_leg_coverage(
        work,
        main_run,
        leg="check-linux-3.14",
        scope="full",
        packages=(),
        units={"packages/core": core_unit},
    )
    _write_run_leg_coverage(
        work,
        main_run,
        leg="check-linux-gpu-3.14",
        scope="full",
        packages=(),
        units={"packages/cuda": cuda_unit},
    )

    every, due = cov_union.expected_legs(work, main_run)
    assert every == ["check-linux-3.14", "check-linux-gpu-3.14"]
    assert due == ["check-linux-3.14", "check-linux-gpu-3.14"]
    # Without a shard plan on the run, optional legs stay in every but not due.
    unplanned_run = RunContext("github", "999", "push", "refs/heads/main", sha)
    every_u, due_u = cov_union.expected_legs(work, unplanned_run)
    assert every_u == ["check-linux-3.14", "check-linux-gpu-3.14"]
    assert due_u == ["check-linux-3.14"]

    judged = cov_union.combine_union(work, pkgs)
    assert [p.path for p in judged] == ["packages/core", "packages/cuda"]

    # 2. CPU-only PR where ci.legs omitted check-linux-gpu-3.14:
    #    linux-gpu is in every (carried as ABSENT from main), NOT in due!
    for child in (work / ".workshop" / "run-legs").iterdir():
        for f in child.iterdir():
            f.unlink()
        child.rmdir()

    pr_run = RunContext(
        "github",
        "101",
        "pull_request",
        "refs/pull/5/merge",
        sha,
        base_ref="main",
        head_ref="feat/cpu",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    assert write_shard_plan(work, "101", {"check-linux-3.14": 1}, store=store) == ""
    _write_run_leg_coverage(
        work,
        pr_run,
        leg="check-linux-3.14",
        scope="full",
        packages=(),
        units={"packages/core": core_unit},
    )

    every_pr, due_pr = cov_union.expected_legs(work, pr_run)
    assert every_pr == ["check-linux-3.14", "check-linux-gpu-3.14"]
    assert due_pr == ["check-linux-3.14"]

    capsys.readouterr()
    judged_pr = cov_union.combine_union(work, pkgs)
    out_pr = capsys.readouterr().out
    assert [p.path for p in judged_pr] == ["packages/core", "packages/cuda"]
    assert "[ci] optional-runners" in out_pr
    assert "packages/cuda on check-linux-gpu-3.14: reused" in out_pr

    # 3. PR where check-linux-gpu-3.14 was planned but died before upload -> fails.
    pr_died = RunContext(
        "github",
        "102",
        "pull_request",
        "refs/pull/6/merge",
        sha,
        base_ref="main",
        head_ref="feat/gpu-died",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_died)
    assert (
        write_shard_plan(
            work,
            "102",
            {"check-linux-3.14": 1, "check-linux-gpu-3.14": 1},
            store=store,
        )
        == ""
    )
    with pytest.raises(Failed, match=r"leg check-linux-gpu-3\.14 left no parts"):
        cov_union.combine_union(work, pkgs)


def _make_test_routes_repo(tmp_path: Path) -> tuple[Path, git.StateStore]:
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
        'extensions = ["pytest"]\n\n'
        "[ci]\n"
        'runners = ["linux", "macos"]\n'
        'pull-request-runners = ["linux", "macos"]\n'
        'optional-runners = ["linux-gpu"]\n'
        'python-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    ml = work / "packages" / "ml"
    (ml / "src").mkdir(parents=True)
    (ml / "tests" / "gpu").mkdir(parents=True)
    (ml / "tests" / "coreml").mkdir(parents=True)
    (ml / "workshop.toml").write_text(
        'name = "demo-ml"\n'
        'extensions = ["python"]\n'
        "[tests]\n"
        'selection = "on"\n\n'
        "[[ci.test-routes]]\n"
        'paths = ["tests/gpu/**"]\n'
        'runners = ["linux-gpu"]\n\n'
        "[[ci.test-routes]]\n"
        'paths = ["tests/coreml/**"]\n'
        'runners = ["macos"]\n',
        encoding="utf-8",
    )
    (ml / "pyproject.toml").write_text(
        '[project]\nname = "demo-ml"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (ml / "src" / "ml.py").write_text(
        "CPU = 1\nGPU = 2\nCOREML = 3\n",
        encoding="utf-8",
    )
    (ml / "tests" / "test_cpu.py").write_text(
        "def test_cpu() -> None:\n    assert True\n", encoding="utf-8"
    )
    (ml / "tests" / "gpu" / "test_cuda.py").write_text(
        "def test_cuda() -> None:\n    assert True\n", encoding="utf-8"
    )
    (ml / "tests" / "coreml" / "test_coreml.py").write_text(
        "def test_coreml() -> None:\n    assert True\n", encoding="utf-8"
    )

    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


def _stored_item_unit(
    work: Path,
    item_path: str,
    src_file: str,
    lines_hit: set[int],
    key: str,
    run_id: str,
    sha: str,
) -> cov_record.Unit:
    digest = cov_format.digest((work / src_file).read_bytes())
    part = cov_format.Part(
        unit=item_path,
        measurer=cov_format.Measurer("pytest"),
        files={
            src_file: cov_format.Entry(
                digest=digest,
                statements=frozenset({1, 2, 3}),
                counts=dict.fromkeys(lines_hit, 1),
            )
        },
        contexts=(f"{item_path}::test_it",),
    )
    return cov_leg._stored_unit([part], item_path, key, run_id, sha)


def test_test_routes_expand_units_and_union_across_cpu_gpu_coreml(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """expand_units filters per leg and combine_union merges disjoint routed parts."""
    from extensions_coverage_workspace import skip_unless_installed

    skip_unless_installed("pytest")
    from livery.extensions.coverage._parts import read_union

    work, store = _make_test_routes_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    pkgs = discover_packages(work)
    sha = git.head_sha(work)

    # 1. leg_units_of includes packages/ml on linux, macos, AND linux-gpu (test-routes).
    assert [
        u.path for u in cov_leg.leg_units_of(work, pkgs, leg="check-linux-3.14")
    ] == ["packages/ml"]
    assert [
        u.path for u in cov_leg.leg_units_of(work, pkgs, leg="check-linux-gpu-3.14")
    ] == ["packages/ml"]
    assert [
        u.path for u in cov_leg.leg_units_of(work, pkgs, leg="check-macos-3.14")
    ] == ["packages/ml"]

    # 2. expand_units scopes per-item units strictly by leg!
    assert [u.path for u in cov_leg.expand_units(work, pkgs)] == [
        "packages/ml/tests/coreml/test_coreml.py",
        "packages/ml/tests/gpu/test_cuda.py",
        "packages/ml/tests/test_cpu.py",
    ]
    assert [
        u.path for u in cov_leg.expand_units(work, pkgs, leg="check-linux-3.14")
    ] == ["packages/ml/tests/test_cpu.py"]
    assert [
        u.path for u in cov_leg.expand_units(work, pkgs, leg="check-linux-gpu-3.14")
    ] == ["packages/ml/tests/gpu/test_cuda.py"]
    assert [
        u.path for u in cov_leg.expand_units(work, pkgs, leg="check-macos-3.14")
    ] == [
        "packages/ml/tests/coreml/test_coreml.py",
        "packages/ml/tests/test_cpu.py",
    ]

    # 3. Full run across linux (line 1), linux-gpu (line 2), macos (lines 1 + 3).
    main_run = RunContext("github", "300", "push", "refs/heads/main", sha)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: main_run)
    assert (
        write_shard_plan(
            work,
            "300",
            {
                "check-linux-3.14": 1,
                "check-macos-3.14": 1,
                "check-linux-gpu-3.14": 1,
            },
            store=store,
        )
        == ""
    )
    every, due = cov_union.expected_legs(work, main_run)
    assert every == [
        "check-linux-3.14",
        "check-macos-3.14",
        "check-linux-gpu-3.14",
    ]
    assert due == [
        "check-linux-3.14",
        "check-macos-3.14",
        "check-linux-gpu-3.14",
    ]

    cpu_item = "packages/ml/tests/test_cpu.py"
    gpu_item = "packages/ml/tests/gpu/test_cuda.py"
    coreml_item = "packages/ml/tests/coreml/test_coreml.py"
    src_file = "packages/ml/src/ml.py"

    cpu_unit = _stored_item_unit(work, cpu_item, src_file, {1}, "fp-cpu", "300", sha)
    gpu_unit = _stored_item_unit(work, gpu_item, src_file, {2}, "fp-gpu", "300", sha)
    coreml_unit = _stored_item_unit(
        work, coreml_item, src_file, {3}, "fp-coreml", "300", sha
    )

    _write_run_leg_coverage(
        work,
        main_run,
        leg="check-linux-3.14",
        scope="full",
        packages=(),
        units={cpu_item: cpu_unit},
    )
    _write_run_leg_coverage(
        work,
        main_run,
        leg="check-linux-gpu-3.14",
        scope="full",
        packages=(),
        units={gpu_item: gpu_unit},
    )
    _write_run_leg_coverage(
        work,
        main_run,
        leg="check-macos-3.14",
        scope="full",
        packages=(),
        units={cpu_item: cpu_unit, coreml_item: coreml_unit},
    )

    judged = cov_union.combine_union(work, pkgs)
    assert [p.path for p in judged] == ["packages/ml"]
    unioned = read_union(work)
    assert unioned is not None
    assert set(unioned.files[src_file].entry.counts.keys()) == {1, 2, 3}

    # 4. CPU-only PR where ci.legs omitted linux-gpu: carries gpu_item as ABSENT!
    for child in (work / ".workshop" / "run-legs").iterdir():
        for f in child.iterdir():
            f.unlink()
        child.rmdir()

    pr_run = RunContext(
        "github",
        "301",
        "pull_request",
        "refs/pull/10/merge",
        sha,
        base_ref="main",
        head_ref="feat/cpu-edit",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    assert (
        write_shard_plan(
            work,
            "301",
            {"check-linux-3.14": 1, "check-macos-3.14": 1},
            store=store,
        )
        == ""
    )
    _write_run_leg_coverage(
        work,
        pr_run,
        leg="check-linux-3.14",
        scope="full",
        packages=(),
        units={cpu_item: cpu_unit},
    )
    _write_run_leg_coverage(
        work,
        pr_run,
        leg="check-macos-3.14",
        scope="full",
        packages=(),
        units={cpu_item: cpu_unit, coreml_item: coreml_unit},
    )
    capsys.readouterr()
    judged_pr = cov_union.combine_union(work, pkgs)
    out_pr = capsys.readouterr().out
    assert [p.path for p in judged_pr] == ["packages/ml"]
    assert (
        "packages/ml on check-linux-gpu-3.14: reused rollup (1 unit(s)), main's record"
        in out_pr
    )
    pr_unioned = read_union(work)
    assert pr_unioned is not None
    assert set(pr_unioned.files[src_file].entry.counts.keys()) == {1, 2, 3}

    # 5. planned_top_up_items on check-linux-gpu-3.14 only considers gpu_item!
    extra = cov_leg.planned_top_up_items(
        work,
        leg="check-linux-gpu-3.14",
        suites=pkgs,
        selected=frozenset(),
        skipped_fingerprints={gpu_item: "fp-different"},
        scope="full",
        scope_packages=(),
        run=pr_run,
        extra_bases=(),
    )
    assert extra == (gpu_item,)


def test_combine_union_platform_neutral_multi_os_pr_and_degraded_failover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Platform-neutral packages skip macOS/Windows legs in 3-OS PRs and fail over."""
    from datetime import UTC, datetime, timedelta

    from livery.extensions.coverage._parts import read_union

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
        'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'pull-request-runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    for name, extra in (
        ("base", ""),
        ("neutral", "[ci]\nplatform-neutral = true\n"),
    ):
        pkg = work / "packages" / name
        (pkg / "src").mkdir(parents=True)
        (pkg / "tests").mkdir(parents=True)
        (pkg / "workshop.toml").write_text(
            f'name = "demo-{name}"\nextensions = []\n{extra}',
            encoding="utf-8",
        )
        (pkg / "src" / f"{name}.py").write_text(f"VAL = {name!r}\n", encoding="utf-8")
        (pkg / "tests" / f"test_{name}.py").write_text(
            f"def test_{name}() -> None:\n    assert True\n", encoding="utf-8"
        )

    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")
    store = dataclasses.replace(state_store(work), in_ci=True)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)

    pkgs = discover_packages(work)
    sha = git.head_sha(work)
    keys = cov_record.unit_keys(work, pkgs, pkgs)

    # 1. Normal 3-OS PR touching base + dependent neutral package:
    #    leg_units_of includes neutral ONLY on ubuntu-latest, NOT macOS or Windows.
    pr_run = RunContext(
        "github",
        "401",
        "pull_request",
        "refs/pull/4/merge",
        sha,
        base_ref="main",
        head_ref="feat/base-change",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    assert [
        u.path for u in cov_leg.leg_units_of(work, pkgs, leg="check-ubuntu-latest-3.14")
    ] == ["packages/base", "packages/neutral"]
    assert [
        u.path for u in cov_leg.leg_units_of(work, pkgs, leg="check-macos-latest-3.14")
    ] == ["packages/base"]
    assert [
        u.path
        for u in cov_leg.leg_units_of(work, pkgs, leg="check-windows-latest-3.14")
    ] == ["packages/base"]

    base_unit = _stored_unit_for(
        work,
        "packages/base",
        "packages/base/src/base.py",
        keys["packages/base"],
        "401",
        sha,
    )
    neutral_unit = _stored_unit_for(
        work,
        "packages/neutral",
        "packages/neutral/src/neutral.py",
        keys["packages/neutral"],
        "401",
        sha,
    )
    _write_run_leg_coverage(
        work,
        pr_run,
        leg="check-ubuntu-latest-3.14",
        scope="full",
        packages=(),
        units={"packages/base": base_unit, "packages/neutral": neutral_unit},
    )
    _write_run_leg_coverage(
        work,
        pr_run,
        leg="check-macos-latest-3.14",
        scope="full",
        packages=(),
        units={"packages/base": base_unit},
    )
    _write_run_leg_coverage(
        work,
        pr_run,
        leg="check-windows-latest-3.14",
        scope="full",
        packages=(),
        units={"packages/base": base_unit},
    )

    judged = cov_union.combine_union(work, pkgs)
    assert [p.path for p in judged] == ["packages/base", "packages/neutral"]
    unioned = read_union(work)
    assert unioned is not None
    assert "packages/base/src/base.py" in unioned.files
    assert "packages/neutral/src/neutral.py" in unioned.files

    # 2. Degraded failover: ubuntu-latest degraded -> macos-latest becomes primary
    #    and measures packages/neutral; combine_union passes 100% cleanly!
    for child in (work / ".workshop" / "run-legs").iterdir():
        for f in child.iterdir():
            f.unlink()
        child.rmdir()

    future = (datetime.now(UTC) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv("LIVERY_SKIP_RUNNERS", f"ubuntu-latest@{future}")
    degraded_run = RunContext(
        "github",
        "402",
        "pull_request",
        "refs/pull/4/merge",
        sha,
        base_ref="main",
        head_ref="feat/base-change",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: degraded_run)
    assert [
        u.path for u in cov_leg.leg_units_of(work, pkgs, leg="check-macos-latest-3.14")
    ] == ["packages/base", "packages/neutral"]
    assert [
        u.path
        for u in cov_leg.leg_units_of(work, pkgs, leg="check-windows-latest-3.14")
    ] == ["packages/base"]

    _write_run_leg_coverage(
        work,
        degraded_run,
        leg="check-macos-latest-3.14",
        scope="full",
        packages=(),
        units={"packages/base": base_unit, "packages/neutral": neutral_unit},
    )
    _write_run_leg_coverage(
        work,
        degraded_run,
        leg="check-windows-latest-3.14",
        scope="full",
        packages=(),
        units={"packages/base": base_unit},
    )
    judged_degraded = cov_union.combine_union(work, pkgs)
    assert [p.path for p in judged_degraded] == ["packages/base", "packages/neutral"]
    degraded_union = read_union(work)
    assert degraded_union is not None
    assert "packages/neutral/src/neutral.py" in degraded_union.files
