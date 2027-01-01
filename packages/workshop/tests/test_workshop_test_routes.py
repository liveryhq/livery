"""Tests for Phase 3: sub-package [[ci.test-routes]] per-test-file runner routing."""

from __future__ import annotations

import dataclasses
import hashlib
from pathlib import Path

import pytest

from livery import git
from livery.footman import Failed
from livery.git.testing import seeded
from livery.workshop import (
    _governance,
    _packages,
    _phases,
    _plan,
    _proved,
    _quality,
    _steps,
    discover_packages,
    state_store,
)
from livery.workshop._packages import TestRoute
from livery.workshop._runners import (
    LOCAL_RUNNER_VARIABLE,
    filter_test_files_for_leg,
    package_all_runners,
    package_runs_test_routes_only_on_leg,
    package_test_route_runners,
    targeted_optional_runners,
    test_file_route,
    test_file_runners,
    test_file_runs_on_leg,
    validate_package_test_routes,
)
from livery.workshop._steps import PACKAGE, WORKSPACE, StepRecord, register_step
from livery.workshop_sdk import RunContext, match_route_path


def _build_ml_repo(
    base: Path,
    *,
    root_ci: str = (
        'runners = ["linux", "windows", "macos"]\n'
        'optional-runners = ["linux-gpu"]\n'
        'python-versions = ["3.14"]\n'
        "[ci.platform-runners]\n"
        'linux-gpu = ["self-hosted", "linux", "gpu"]\n'
    ),
    ml_extra: str = (
        '[tests]\nselection = "on"\n\n'
        "[[ci.test-routes]]\n"
        'paths = ["tests/gpu/**"]\n'
        'runners = ["linux-gpu"]\n\n'
        "[[ci.test-routes]]\n"
        'paths = ["tests/coreml/**"]\n'
        'runners = ["macos"]\n'
    ),
    extra_packages: dict[str, str] | None = None,
    with_owners: bool = False,
) -> None:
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

    owners_block = ""
    if with_owners:
        owners_block = (
            '\n[forge]\nkind = "github"\nowner = "acme"\n'
            '\n[owners]\nusers = ["alice"]\n'
        )
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n'
        f"{owners_block}\n[ci]\n{root_ci}",
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )

    ml = work / "packages" / "ml"
    (ml / "src" / "ml").mkdir(parents=True)
    (ml / "tests" / "gpu").mkdir(parents=True)
    (ml / "tests" / "coreml").mkdir(parents=True)
    (ml / "workshop.toml").write_text(
        f'name = "demo-ml"\n{ml_extra}',
        encoding="utf-8",
    )
    (ml / "pyproject.toml").write_text(
        '[project]\nname = "demo-ml"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (ml / "src" / "ml" / "cpu.py").write_text("CPU = 1\n", encoding="utf-8")
    (ml / "src" / "ml" / "cuda.py").write_text("CUDA = 1\n", encoding="utf-8")
    (ml / "tests" / "test_cpu.py").write_text(
        "def test_cpu() -> None:\n    assert True\n", encoding="utf-8"
    )
    (ml / "tests" / "gpu" / "test_cuda.py").write_text(
        "def test_cuda() -> None:\n    assert True\n", encoding="utf-8"
    )
    (ml / "tests" / "coreml" / "test_coreml.py").write_text(
        "def test_coreml() -> None:\n    assert True\n", encoding="utf-8"
    )

    pkg_extras = {"core": ""} if extra_packages is None else extra_packages
    for name, extra_toml in pkg_extras.items():
        pkg = work / "packages" / name
        (pkg / "src").mkdir(parents=True)
        (pkg / "tests").mkdir(parents=True)
        (pkg / "workshop.toml").write_text(
            f'name = "demo-{name}"\n{extra_toml}',
            encoding="utf-8",
        )
        (pkg / "pyproject.toml").write_text(
            f'[project]\nname = "demo-{name}"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        (pkg / "src" / f"{name}.py").write_text(f"VAL = {name!r}\n", encoding="utf-8")
        (pkg / "tests" / f"test_{name}.py").write_text(
            f"def test_{name}() -> None:\n    assert True\n", encoding="utf-8"
        )

    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")


def _init_ml_repo(
    tmp_path: Path,
    *,
    root_ci: str = (
        'runners = ["linux", "windows", "macos"]\n'
        'optional-runners = ["linux-gpu"]\n'
        'python-versions = ["3.14"]\n'
        "[ci.platform-runners]\n"
        'linux-gpu = ["self-hosted", "linux", "gpu"]\n'
    ),
    ml_extra: str = (
        '[tests]\nselection = "on"\n\n'
        "[[ci.test-routes]]\n"
        'paths = ["tests/gpu/**"]\n'
        'runners = ["linux-gpu"]\n\n'
        "[[ci.test-routes]]\n"
        'paths = ["tests/coreml/**"]\n'
        'runners = ["macos"]\n'
    ),
    extra_packages: dict[str, str] | None = None,
    with_owners: bool = False,
) -> tuple[Path, git.StateStore]:
    seeded(
        _build_ml_repo,
        tmp_path,
        root_ci=root_ci,
        ml_extra=ml_extra,
        extra_packages=extra_packages,
        with_owners=with_owners,
    )
    work = tmp_path / "work"
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


# --- Refusals first ----------------------------------------------------------


def test_test_routes_refuses_bad_contract_shapes_and_traversal(tmp_path: Path) -> None:
    """_validate_test_routes refuses malformed tables, empty lists, / and .. paths."""
    work, _store = _init_ml_repo(tmp_path, extra_packages={})
    contract = work / "packages" / "ml" / "workshop.toml"

    tick = 0

    def write_routes(body: str) -> None:
        nonlocal tick
        tick += 1
        contract.write_text(
            f'name = "demo-ml"\n{body}',
            encoding="utf-8",
        )
        st = contract.stat()
        import os

        os.utime(contract, ns=(st.st_atime_ns, st.st_mtime_ns + tick * 1_000_000))

    # Empty paths list refuses.
    write_routes('[[ci.test-routes]]\npaths = []\nrunners = ["linux-gpu"]\n')
    with pytest.raises(ValueError, match="paths must be a non-empty list"):
        discover_packages(work)

    # Empty runners list refuses.
    write_routes('[[ci.test-routes]]\npaths = ["tests/gpu/**"]\nrunners = []\n')
    with pytest.raises(ValueError, match="runners must be a non-empty list"):
        discover_packages(work)

    # Leading slash refuses.
    write_routes(
        '[[ci.test-routes]]\npaths = ["/tests/gpu/**"]\nrunners = ["linux-gpu"]\n'
    )
    with pytest.raises(ValueError, match="must be package-relative"):
        discover_packages(work)

    # Drive prefix refuses.
    write_routes(
        '[[ci.test-routes]]\npaths = ["C:/tests/gpu/**"]\nrunners = ["linux-gpu"]\n'
    )
    with pytest.raises(ValueError, match="must be package-relative"):
        discover_packages(work)

    # Parent directory traversal refuses.
    write_routes(
        '[[ci.test-routes]]\npaths = ["../core/tests/**"]\nrunners = ["linux-gpu"]\n'
    )
    with pytest.raises(ValueError, match=r"must not traverse with '\.\.'"):
        discover_packages(work)

    # Empty pattern after ./ stripping refuses.
    write_routes('[[ci.test-routes]]\npaths = ["./"]\nrunners = ["linux-gpu"]\n')
    with pytest.raises(ValueError, match="must not be empty"):
        discover_packages(work)

    # Blank pattern refuses.
    write_routes('[[ci.test-routes]]\npaths = ["  "]\nrunners = ["linux-gpu"]\n')
    with pytest.raises(ValueError, match="empty or non-string"):
        discover_packages(work)

    # Duplicate runner in route refuses.
    write_routes(
        '[[ci.test-routes]]\npaths = ["tests/gpu/**"]\n'
        'runners = ["linux-gpu", "linux-gpu"]\n'
    )
    with pytest.raises(ValueError, match="more than once"):
        discover_packages(work)

    # Bad runner name refuses.
    write_routes(
        '[[ci.test-routes]]\npaths = ["tests/gpu/**"]\nrunners = ["bad name"]\n'
    )
    with pytest.raises(ValueError, match="invalid runner name"):
        discover_packages(work)

    # Non-list / non-table direct unit tests on _validate_test_routes.
    with pytest.raises(ValueError, match="must be a list of route tables"):
        _packages._validate_test_routes("ml", "not-a-list")
    with pytest.raises(ValueError, match="must be a table"):
        _packages._validate_test_routes("ml", ["not-a-table"])


def test_test_routes_refuses_undeclared_runner_and_conflicting_overlaps(
    tmp_path: Path,
) -> None:
    """Undeclared runners and overlapping conflicting routes refuse clearly."""
    work, _store = _init_ml_repo(
        tmp_path,
        ml_extra=(
            '[[ci.test-routes]]\npaths = ["tests/gpu/**"]\nrunners = ["rogue-gpu"]\n'
        ),
        extra_packages={},
    )
    pkgs = discover_packages(work)
    root_ci = {"runners": ["linux", "macos"], "optional-runners": ["linux-gpu"]}

    with pytest.raises(
        Failed,
        match=r"packages/ml: \[\[ci\.test-routes\]\] names rogue-gpu",
    ):
        validate_package_test_routes(pkgs[0], root_ci)

    with pytest.raises(Failed, match="rogue-gpu"):
        test_file_runners(pkgs[0], "tests/gpu/test_cuda.py", root_ci)

    problems = _packages.graph_problems(work, pkgs)
    assert any("rogue-gpu" in line for line in problems)

    # Conflicting overlap on discovered test file tests/gpu/test_cuda.py.
    (work / "packages" / "ml" / "workshop.toml").write_text(
        'name = "demo-ml"\n'
        '[[ci.test-routes]]\npaths = ["tests/gpu/**"]\nrunners = ["linux-gpu"]\n'
        '[[ci.test-routes]]\npaths = ["tests/**/test_cuda.py"]\nrunners = ["macos"]\n',
        encoding="utf-8",
    )
    pkgs_overlap = discover_packages(work)
    with pytest.raises(
        Failed,
        match=r"packages/ml: test file 'tests/gpu/test_cuda\.py' matches conflicting",
    ):
        validate_package_test_routes(pkgs_overlap[0], root_ci)

    with pytest.raises(Failed, match="matches conflicting"):
        test_file_route(pkgs_overlap[0], "packages/ml/tests/gpu/test_cuda.py")

    problems_overlap = _packages.graph_problems(work, pkgs_overlap)
    assert any("tests/gpu/test_cuda.py" in line for line in problems_overlap)

    # Identical pattern assigned to conflicting runner sets refuses even with no file.
    (work / "packages" / "ml" / "workshop.toml").write_text(
        'name = "demo-ml"\n'
        '[[ci.test-routes]]\npaths = ["tests/none/**"]\nrunners = ["linux-gpu"]\n'
        '[[ci.test-routes]]\npaths = ["tests/none/**"]\nrunners = ["macos"]\n',
        encoding="utf-8",
    )
    pkgs_dup = discover_packages(work)
    with pytest.raises(Failed, match="conflicting runner sets"):
        validate_package_test_routes(pkgs_dup[0], root_ci)

    # Overlapping routes with the SAME runner set are allowed deterministically.
    (work / "packages" / "ml" / "workshop.toml").write_text(
        'name = "demo-ml"\n'
        '[[ci.test-routes]]\npaths = ["tests/gpu/**"]\nrunners = ["linux-gpu"]\n'
        '[[ci.test-routes]]\npaths = ["tests/**/test_cuda.py"]\n'
        'runners = ["linux-gpu"]\n',
        encoding="utf-8",
    )
    pkgs_same = discover_packages(work)
    validate_package_test_routes(pkgs_same[0], root_ci)
    matched = test_file_route(pkgs_same[0], "tests/gpu/test_cuda.py")
    assert matched == TestRoute(paths=("tests/gpu/**",), runners=("linux-gpu",))


# --- Glob matching and leg/local resolution ----------------------------------


def test_match_route_path_globs_and_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """match_route_path handles **, *, ?, exact files; helpers normalize paths."""
    assert match_route_path("tests/gpu/test_a.py", "tests/gpu/**") is True
    assert match_route_path("tests/gpu/sub/deep/test_b.py", "tests/gpu/**") is True
    assert match_route_path("tests/gpu_extra/test_a.py", "tests/gpu/**") is False
    assert match_route_path("tests/test_cuda_gpu.py", "tests/test_*_gpu.py") is True
    assert (
        match_route_path("tests/sub/test_cuda_gpu.py", "tests/test_*_gpu.py") is False
    )
    assert match_route_path("tests/test_cuda_gpu.py", "tests/**/test_*_gpu.py") is True
    assert (
        match_route_path("tests/a/b/test_cuda_gpu.py", "tests/**/test_*_gpu.py") is True
    )
    assert match_route_path("tests/test_1.py", "tests/test_?.py") is True
    assert match_route_path("tests/test_12.py", "tests/test_?.py") is False
    assert match_route_path("any/file.py", "**") is True
    assert match_route_path("", "tests/**") is False
    assert match_route_path("./tests/gpu/test_a.py", "./tests/gpu/**") is True

    work, _store = _init_ml_repo(tmp_path)
    pkgs = discover_packages(work)
    ml = next(p for p in pkgs if p.path == "packages/ml")
    root_ci = {
        "runners": ["linux", "windows", "macos"],
        "optional-runners": ["linux-gpu"],
    }

    assert package_test_route_runners(ml) == ("linux-gpu", "macos")
    assert package_all_runners(ml, root_ci) == (
        "linux",
        "windows",
        "macos",
        "linux-gpu",
    )
    assert targeted_optional_runners(work, pkgs, root_ci) == ("linux-gpu",)

    # Both package-relative and repo-relative paths resolve identically.
    assert test_file_runners(ml, "tests/gpu/test_cuda.py", root_ci) == ("linux-gpu",)
    assert test_file_runners(ml, "packages/ml/tests/gpu/test_cuda.py", root_ci) == (
        "linux-gpu",
    )
    assert test_file_runners(
        ml, "packages/ml/tests/coreml/test_coreml.py", root_ci
    ) == ("macos",)
    assert test_file_runners(ml, "packages/ml/tests/test_cpu.py", root_ci) == (
        "linux",
        "windows",
        "macos",
    )

    # CI leg checks.
    ci_linux = RunContext(
        "github", "1", "pull_request", "refs/pull/1/merge", leg="check-linux-3.14"
    )
    ci_mac = RunContext(
        "github", "1", "pull_request", "refs/pull/1/merge", leg="check-macos-3.14"
    )
    ci_gpu = RunContext(
        "github", "1", "pull_request", "refs/pull/1/merge", leg="check-linux-gpu-3.14"
    )
    ci_gate = RunContext("github", "1", "pull_request", "refs/pull/1/merge", leg="gate")

    assert package_runs_test_routes_only_on_leg(ml, root_ci, run=ci_gpu) is True
    assert package_runs_test_routes_only_on_leg(ml, root_ci, run=ci_linux) is False
    assert package_runs_test_routes_only_on_leg(ml, root_ci, run=ci_mac) is False
    assert package_runs_test_routes_only_on_leg(ml, root_ci, run=ci_gate) is False
    assert package_runs_test_routes_only_on_leg(ml, root_ci, run=None) is False

    assert test_file_runs_on_leg(ml, "tests/test_cpu.py", root_ci, run=ci_linux) is True
    assert (
        test_file_runs_on_leg(ml, "tests/gpu/test_cuda.py", root_ci, run=ci_linux)
        is False
    )
    assert (
        test_file_runs_on_leg(ml, "tests/coreml/test_coreml.py", root_ci, run=ci_linux)
        is False
    )

    assert test_file_runs_on_leg(ml, "tests/test_cpu.py", root_ci, run=ci_mac) is True
    assert (
        test_file_runs_on_leg(ml, "tests/gpu/test_cuda.py", root_ci, run=ci_mac)
        is False
    )
    assert (
        test_file_runs_on_leg(ml, "tests/coreml/test_coreml.py", root_ci, run=ci_mac)
        is True
    )

    assert test_file_runs_on_leg(ml, "tests/test_cpu.py", root_ci, run=ci_gpu) is False
    assert (
        test_file_runs_on_leg(ml, "tests/gpu/test_cuda.py", root_ci, run=ci_gpu) is True
    )
    assert (
        test_file_runs_on_leg(ml, "tests/coreml/test_coreml.py", root_ci, run=ci_gpu)
        is False
    )
    assert (
        test_file_runs_on_leg(ml, "tests/gpu/test_cuda.py", root_ci, run=ci_gate)
        is True
    )

    # Local checks (outside CI): optional-runner routes skip by default;
    # default-runner routes filter by host OS family; FM_RUNNER opts in!
    monkeypatch.delenv(LOCAL_RUNNER_VARIABLE, raising=False)
    assert (
        test_file_runs_on_leg(
            ml, "tests/test_cpu.py", root_ci, run=None, local_os="linux"
        )
        is True
    )
    assert (
        test_file_runs_on_leg(
            ml, "tests/gpu/test_cuda.py", root_ci, run=None, local_os="linux"
        )
        is False
    )
    assert (
        test_file_runs_on_leg(
            ml, "tests/coreml/test_coreml.py", root_ci, run=None, local_os="linux"
        )
        is False
    )
    assert (
        test_file_runs_on_leg(
            ml, "tests/coreml/test_coreml.py", root_ci, run=None, local_os="darwin"
        )
        is True
    )
    assert (
        test_file_runs_on_leg(
            ml, "tests/gpu/test_cuda.py", root_ci, run=None, local_os="darwin"
        )
        is False
    )

    # FM_RUNNER env var opts in locally!
    monkeypatch.setenv(LOCAL_RUNNER_VARIABLE, "linux-gpu")
    assert (
        test_file_runs_on_leg(
            ml, "tests/gpu/test_cuda.py", root_ci, run=None, local_os="linux"
        )
        is True
    )
    assert (
        test_file_runs_on_leg(
            ml, "tests/test_cpu.py", root_ci, run=None, local_os="linux"
        )
        is False
    )

    # filter_test_files_for_leg helper splits kept and skipped.
    all_files = (
        "packages/ml/tests/test_cpu.py",
        "packages/ml/tests/gpu/test_cuda.py",
        "packages/ml/tests/coreml/test_coreml.py",
    )
    kept, skipped = filter_test_files_for_leg(work, ml, all_files, run=ci_gpu)
    assert kept == ("packages/ml/tests/gpu/test_cuda.py",)
    assert skipped == (
        "packages/ml/tests/test_cpu.py",
        "packages/ml/tests/coreml/test_coreml.py",
    )


# --- Per-leg test-route-only candidate scoping -------------------------------


def test_test_route_only_leg_runs_only_test_phase_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On linux-gpu, a test-route-only package runs ONLY phase=='test' steps."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python")
    work, _store = _init_ml_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: work)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("WORKSHOP_LEG", "check-linux-gpu-3.14")

    state = _steps.snapshot()
    ran_steps: list[tuple[str, str]] = []
    try:
        monkeypatch.setattr(_steps, "_STEPS", {})
        register_step(
            StepRecord(
                "ruff",
                "lint",
                lambda ctx: ran_steps.append(("lint.ruff", str(ctx.package))),
                scope=WORKSPACE,
                extensions=("python",),
            )
        )
        register_step(
            StepRecord(
                "mypy",
                "typecheck",
                lambda ctx: ran_steps.append(("typecheck.mypy", ctx.member.path)),
                scope=PACKAGE,
                extensions=("python",),
            )
        )
        register_step(
            StepRecord(
                "check",
                "drift",
                lambda _ctx: ran_steps.append(("drift.check", ".")),
                scope=WORKSPACE,
            )
        )
        register_step(
            StepRecord(
                "pytest",
                "examples",
                lambda ctx: ran_steps.append(
                    (
                        "examples.pytest",
                        ",".join(
                            p.path
                            for p in _steps.scoped_packages(ctx, "examples.pytest")
                        ),
                    )
                ),
                scope=WORKSPACE,
                extensions=("python",),
            )
        )
        register_step(
            StepRecord(
                "pytest",
                "test",
                lambda ctx: ran_steps.append(
                    (
                        "test.pytest",
                        ",".join(
                            p.path for p in _steps.scoped_packages(ctx, "test.pytest")
                        ),
                    )
                ),
                scope=WORKSPACE,
                extensions=("python",),
            )
        )

        ctx = _quality._context()
        assert [p.path for p in ctx.judged] == ["packages/ml"]
        assert ctx.test_only_packages == frozenset({"packages/ml"})
        assert ctx.is_test_routes_only is True

        candidates = _quality._candidate_units(ctx)
        assert [(rec.name, tgt) for rec, tgt in candidates] == [
            ("test.pytest", "packages/ml")
        ]
        assert _steps.judges(ctx) == ("test.pytest",)

        _quality.walk(ctx)
        assert ran_steps == [("test.pytest", "packages/ml")]

        # Mixed leg: cuda_only runs all phases; ml runs ONLY test phase!
        cuda_dir = work / "packages" / "cuda_only"
        (cuda_dir / "src").mkdir(parents=True)
        (cuda_dir / "tests").mkdir(parents=True)
        (cuda_dir / "workshop.toml").write_text(
            'name = "demo-cuda-only"\n[ci]\nrunners = ["linux-gpu"]\n',
            encoding="utf-8",
        )
        (cuda_dir / "pyproject.toml").write_text(
            '[project]\nname = "demo-cuda-only"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        (cuda_dir / "src" / "c.py").write_text("X = 1\n", encoding="utf-8")
        (cuda_dir / "tests" / "test_c.py").write_text(
            "def test_c() -> None:\n    assert True\n", encoding="utf-8"
        )

        ran_steps.clear()
        ctx_mixed = _quality._context()
        assert [p.path for p in ctx_mixed.judged] == [
            "packages/cuda_only",
            "packages/ml",
        ]
        assert ctx_mixed.test_only_packages == frozenset({"packages/ml"})
        assert ctx_mixed.is_test_routes_only is False

        mixed_candidates = [
            (rec.name, tgt) for rec, tgt in _quality._candidate_units(ctx_mixed)
        ]
        assert ("lint.ruff", "packages/cuda_only") in mixed_candidates
        assert ("typecheck.mypy", "packages/cuda_only") in mixed_candidates
        assert ("test.pytest", "packages/cuda_only") in mixed_candidates
        assert ("test.pytest", "packages/ml") in mixed_candidates
        assert ("lint.ruff", "packages/ml") not in mixed_candidates
        assert ("typecheck.mypy", "packages/ml") not in mixed_candidates
        assert ("examples.pytest", "packages/ml") not in mixed_candidates

        assert [
            p.path for p in _steps.scoped_packages(ctx_mixed, "examples.pytest")
        ] == ["packages/cuda_only"]
        assert [p.path for p in _steps.scoped_packages(ctx_mixed, "test.pytest")] == [
            "packages/cuda_only",
            "packages/ml",
        ]
        _phases.walk_steps(
            ctx_mixed,
            tuple(_steps.step_for(name) for name in _steps.judges(ctx_mixed)),
        )
        assert ("typecheck.mypy", "packages/cuda_only") in ran_steps
        assert ("typecheck.mypy", "packages/ml") not in ran_steps
        assert ("examples.pytest", "packages/cuda_only") in ran_steps
        assert ("test.pytest", "packages/cuda_only,packages/ml") in ran_steps
    finally:
        _steps.restore(state)


# --- ci.legs per-test-file narrowing on optional runners ---------------------


def _collected_for_test(pkg: _packages.Package) -> tuple[str, ...]:
    base = pkg.directory / "tests"
    if not base.is_dir():
        return ()
    return tuple(
        sorted(
            f"{pkg.path}/tests/{path.relative_to(base).as_posix()}"
            for path in base.rglob("*.py")
            if path.is_file()
            and (path.name.startswith("test_") or path.name.endswith("_test.py"))
        )
    )


def test_plan_legs_skips_linux_gpu_on_cpu_edit_and_spawns_on_cuda_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ci.legs skips linux-gpu on pure-CPU edits and spawns it on CUDA edits."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python")

    work, store = _init_ml_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)

    state = _steps.snapshot()
    try:
        monkeypatch.setattr(_steps, "_STEPS", {})
        register_step(
            StepRecord(
                "pytest",
                "test",
                lambda _ctx: None,
                scope=_steps.UNIT,
                units=_collected_for_test,
                extensions=("python",),
            )
        )

        # Record a proved green item observation on main for test_cuda.py
        # reading ONLY packages/ml/src/ml/cuda.py and the test file itself.
        cuda_src = work / "packages/ml/src/ml/cuda.py"
        cuda_test = work / "packages/ml/tests/gpu/test_cuda.py"
        read_set = _proved.ItemReadSet(
            files={
                "packages/ml/src/ml/cuda.py": hashlib.sha256(
                    cuda_src.read_bytes()
                ).hexdigest(),
                "packages/ml/tests/gpu/test_cuda.py": hashlib.sha256(
                    cuda_test.read_bytes()
                ).hexdigest(),
            }
        )
        gpu_plat = _proved.Platform(os="linux-gpu", image="self", python="3.14.6")
        gpu_obs = _proved.Observation(
            step="test.pytest",
            target="packages/ml/tests/gpu/test_cuda.py",
            verdict=_proved.GREEN,
            fingerprint=read_set.fingerprint(),
            platform=gpu_plat,
            run="10",
            sha=git.head_sha(work),
            branch="main",
            read_set=read_set,
        )
        assert (
            _proved.write_observations(
                work,
                [gpu_obs],
                base=_proved.MAIN,
                leg=git.slug("test-linux-gpu-3.14"),
                store=store,
            )
            == ""
        )

        # PR 1: pure-CPU edit inside packages/ml (src/ml/cpu.py).
        # Even though packages/ml is affected by the PR diff, test_cuda.py
        # never read src/ml/cpu.py -> proved green -> linux-gpu MUST NOT SPAWN!
        git.run(work, "checkout", "-b", "feat/cpu-only-in-ml")
        (work / "packages/ml/src/ml/cpu.py").write_text("CPU = 2\n", encoding="utf-8")
        git.run(work, "add", ".")
        git.run(work, "commit", "-m", "pure cpu edit inside ml")
        pr_cpu = RunContext(
            "github",
            "201",
            "pull_request",
            "refs/pull/1/merge",
            git.head_sha(work),
            base_ref="main",
            head_ref="feat/cpu-only-in-ml",
        )
        matrix_cpu, planned_cpu = _plan.plan_ci(work, run=pr_cpu, store=store)
        out_cpu = capsys.readouterr().out
        assert "test-linux-gpu-3.14" not in planned_cpu
        assert "routed test item(s) proved green; omitted" in out_cpu
        assert [
            (e["os"], e["runs_on"], e["python"]) for e in matrix_cpu["include"]
        ] == [
            ("linux", "ubuntu-latest", "3.14"),
            ("windows", "windows-latest", "3.14"),
            ("macos", "macos-latest", "3.14"),
        ]

        # PR 2: CUDA edit inside packages/ml (src/ml/cuda.py)!
        # Invalidates tests/gpu/test_cuda.py read-set -> linux-gpu MUST SPAWN!
        git.run(work, "checkout", "main")
        git.run(work, "checkout", "-b", "feat/cuda-edit-in-ml")
        (work / "packages/ml/src/ml/cuda.py").write_text("CUDA = 2\n", encoding="utf-8")
        git.run(work, "add", ".")
        git.run(work, "commit", "-m", "cuda edit inside ml")
        pr_cuda = RunContext(
            "github",
            "202",
            "pull_request",
            "refs/pull/2/merge",
            git.head_sha(work),
            base_ref="main",
            head_ref="feat/cuda-edit-in-ml",
        )
        matrix_cuda, planned_cuda = _plan.plan_ci(work, run=pr_cuda, store=store)
        assert "test-linux-gpu-3.14" in planned_cuda
        assert [
            (e["os"], e["runs_on"], e["python"]) for e in matrix_cuda["include"]
        ] == [
            ("linux", "ubuntu-latest", "3.14"),
            ("windows", "windows-latest", "3.14"),
            ("macos", "macos-latest", "3.14"),
            ("linux-gpu", ["self-hosted", "linux", "gpu"], "3.14"),
        ]

        # PR 3: sharded legs evaluate per-leg routed item counts cleanly.
        (work / "workshop.toml").write_text(
            '[workspace]\nname = "demo"\nextensions = ["python"]\n\n'
            "[ci]\n"
            'runners = ["linux", "macos"]\n'
            'optional-runners = ["linux-gpu"]\n'
            'python-versions = ["3.14"]\n'
            "shards = { linux = 2, linux-gpu = 2 }\n",
            encoding="utf-8",
        )
        capsys.readouterr()
        _m_sharded, planned_sharded = _plan.plan_ci(work, run=pr_cuda, store=store)
        out_sharded = capsys.readouterr().out
        assert "test-linux-gpu-3.14" in planned_sharded
        # test-linux-3.14 sees core + ml CPU (2 items, NOT gpu/coreml);
        # test-linux-gpu-3.14 sees ONLY ml GPU (1 item)!
        assert "test-linux-3.14: 2 of 2 item(s)" in out_sharded
        assert "test-linux-gpu-3.14: 1 of 1 item(s)" in out_sharded

        # Route matching zero test files on disk omits linux-gpu.
        (work / "packages/ml/tests/gpu/test_cuda.py").unlink()
        capsys.readouterr()
        _m_empty, planned_empty = _plan.plan_ci(work, run=pr_cuda, store=store)
        out_empty = capsys.readouterr().out
        assert "test-linux-gpu-3.14" not in planned_empty
        assert "no test files routed to linux-gpu; omitted" in out_empty
    finally:
        _steps.restore(state)


# --- CODEOWNERS governance protection ----------------------------------------


def test_codeowners_protects_packages_declaring_test_routes(tmp_path: Path) -> None:
    """Packages declaring [[ci.test-routes]] project into .workshop-governance.toml."""
    import tomllib

    from livery.workshop._templates import apply_generated, project_drift

    work, _store = _init_ml_repo(tmp_path, with_owners=True)
    priv = _governance.privileged_paths(work)
    assert f"/{_governance.GOVERNANCE_MANIFEST}" in priv
    assert not any(
        p.startswith("/packages/") and p.endswith("/workshop.toml") for p in priv
    )

    co = _governance.codeowners_file(work)
    assert co is not None
    assert f"/{_governance.GOVERNANCE_MANIFEST} @alice" in co.content
    assert "/packages/ml/workshop.toml" not in co.content
    assert "/packages/core/workshop.toml" not in co.content

    manifest = _governance.governance_manifest_file(work)
    assert manifest is not None
    parsed = tomllib.loads(manifest)
    assert "packages/ml" in parsed["package-ci"]
    assert "packages/core" not in parsed["package-ci"]
    apply_generated(work)
    assert project_drift(work) == []
    (work / "packages/ml/workshop.toml").write_text(
        'name = "demo-ml"\n',
        encoding="utf-8",
    )
    assert any(_governance.GOVERNANCE_MANIFEST in line for line in project_drift(work))
