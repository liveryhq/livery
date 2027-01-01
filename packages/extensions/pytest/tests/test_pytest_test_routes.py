"""Tests for [[ci.test-routes]] per-test-file filtering in the pytest extension."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.python import _backend as _python
from livery.workshop import PhaseContext
from livery.workshop import _steps as registry
from livery.workshop._runners import LOCAL_RUNNER_VARIABLE
from livery.workshop._sdk_host import invoke_step_body
from livery.workshop._shard import read_shard
from livery.workshop_sdk import Package, RunContext, Shard, TestRoute

Call = tuple[tuple[str, ...], dict[str, object]]


def _watch(monkeypatch: pytest.MonkeyPatch) -> list[Call]:
    calls: list[Call] = []

    def run_test(*arguments: str, **options: object) -> None:
        calls.append((arguments, options))

    monkeypatch.setattr(_python, "run_test", run_test)
    return calls


def _run_step(ctx: PhaseContext) -> None:
    record = registry.step_for("test.pytest")
    invoke_step_body(
        replace(ctx, step=record.name, phase=record.phase), record, record.run
    )


def _make_routed_workspace(
    tmp_path: Path,
    *,
    with_cpu: bool = True,
    with_gpu: bool = True,
    with_coreml: bool = True,
) -> tuple[Path, Package]:
    root = tmp_path / "ws"
    root.mkdir(parents=True)
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'extensions = ["pytest", "python"]\n\n'
        "[ci]\n"
        'runners = ["linux", "macos"]\n'
        'optional-runners = ["linux-gpu"]\n'
        'python-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    pkg_dir = root / "packages" / "ml"
    (pkg_dir / "tests" / "gpu").mkdir(parents=True)
    (pkg_dir / "tests" / "coreml").mkdir(parents=True)
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-ml"\n', encoding="utf-8"
    )
    (pkg_dir / "workshop.toml").write_text(
        '[[ci.test-routes]]\npaths = ["tests/gpu/**"]\nrunners = ["linux-gpu"]\n'
        '[[ci.test-routes]]\npaths = ["tests/coreml/**"]\nrunners = ["macos"]\n',
        encoding="utf-8",
    )
    if with_cpu:
        (pkg_dir / "tests" / "test_cpu.py").write_text(
            "def test_cpu() -> None:\n    assert True\n", encoding="utf-8"
        )
    if with_gpu:
        (pkg_dir / "tests" / "gpu" / "test_cuda.py").write_text(
            "def test_cuda() -> None:\n    assert True\n", encoding="utf-8"
        )
    if with_coreml:
        (pkg_dir / "tests" / "coreml" / "test_coreml.py").write_text(
            "def test_coreml() -> None:\n    assert True\n", encoding="utf-8"
        )
    pkg = Package(
        directory=pkg_dir,
        path="packages/ml",
        name="acme-ml",
        depends=(),
        extensions=("python",),
        test_routes=(
            TestRoute(paths=("tests/gpu/**",), runners=("linux-gpu",)),
            TestRoute(paths=("tests/coreml/**",), runners=("macos",)),
        ),
    )
    return root, pkg


@pytest.fixture
def registered() -> object:
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    found = declaration("pytest")
    assert found is not None
    register_declared("pytest", found.additions)
    try:
        yield
    finally:
        registry.restore(state)


def test_judge_test_unsharded_filters_by_ci_leg_and_omits_empty_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered: object,
) -> None:
    """Unsharded CI runs filter routed files per leg and omit empty packages."""
    del registered
    root, pkg = _make_routed_workspace(tmp_path)
    calls = _watch(monkeypatch)

    # 1. check-linux-3.14: runs ONLY test_cpu.py!
    ci_linux = RunContext(
        "github", "1", "pull_request", "refs/pull/1/merge", leg="check-linux-3.14"
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: ci_linux)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ci_linux)
    _run_step(PhaseContext(root=root, packages=(pkg,)))
    assert len(calls) == 1
    assert calls[0][1]["selection"] == {
        "packages/ml": ("packages/ml/tests/test_cpu.py",)
    }

    # 2. check-linux-gpu-3.14: runs ONLY gpu/test_cuda.py!
    calls.clear()
    ci_gpu = RunContext(
        "github", "1", "pull_request", "refs/pull/1/merge", leg="check-linux-gpu-3.14"
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: ci_gpu)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ci_gpu)
    _run_step(PhaseContext(root=root, packages=(pkg,)))
    assert len(calls) == 1
    assert calls[0][1]["selection"] == {
        "packages/ml": ("packages/ml/tests/gpu/test_cuda.py",)
    }

    # 3. CI run with ctx.tests still enforces route filtering!
    calls.clear()
    _run_step(
        PhaseContext(
            root=root,
            packages=(pkg,),
            tests={
                "packages/ml": (
                    "packages/ml/tests/test_cpu.py",
                    "packages/ml/tests/gpu/test_cuda.py",
                )
            },
        )
    )
    assert len(calls) == 1
    assert calls[0][1]["selection"] == {
        "packages/ml": ("packages/ml/tests/gpu/test_cuda.py",)
    }

    # 4. Package whose ONLY tests are routed elsewhere is omitted cleanly on linux!
    root2, gpu_only = _make_routed_workspace(
        tmp_path / "only_gpu", with_cpu=False, with_gpu=True, with_coreml=False
    )
    calls.clear()
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: ci_linux)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ci_linux)
    _run_step(PhaseContext(root=root2, packages=(gpu_only,)))
    assert calls == []

    # And on check-linux-gpu-3.14, zero files are skipped so it runs cleanly!
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: ci_gpu)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ci_gpu)
    _run_step(PhaseContext(root=root2, packages=(gpu_only,)))
    assert len(calls) == 1
    assert calls[0][1]["packages"] == (gpu_only,)
    assert calls[0][1]["selection"] == {
        gpu_only.path: (f"{gpu_only.path}/tests/gpu/test_cuda.py",)
    }


def test_judge_test_sharded_partitions_only_leg_routed_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered: object,
) -> None:
    """Sharded CI runs partition only test files routed to the active leg."""
    del registered
    root, pkg = _make_routed_workspace(tmp_path)
    calls = _watch(monkeypatch)
    ci_gpu = RunContext(
        "github",
        "1",
        "pull_request",
        "refs/pull/1/merge",
        leg="check-linux-gpu-3.14-1of2",
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: ci_gpu)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ci_gpu)
    monkeypatch.setattr(
        "livery.workshop._shard.checkout_time",
        lambda _r: datetime(2026, 12, 12, tzinfo=UTC),
    )
    monkeypatch.setattr(
        "livery.workshop._shard.read_durations",
        lambda _r, _leg, before=None: ({}, 0.0, ("r1",), ""),
    )
    _run_step(PhaseContext(root=root, packages=(pkg,), shard=Shard(1, 2)))
    assert len(calls) == 1
    assert calls[0][1]["selection"] == {
        "packages/ml": ("packages/ml/tests/gpu/test_cuda.py",)
    }
    left, _ = read_shard(root)
    assert left is not None
    assert left.items == ("packages/ml/tests/gpu/test_cuda.py",)


def test_local_route_skip_notice_fm_runner_opt_in_and_explicit_cli_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    registered: object,
) -> None:
    """Local runs skip optional routes with notice and allow FM_RUNNER / explicit."""
    del registered
    root, pkg = _make_routed_workspace(tmp_path)
    calls = _watch(monkeypatch)
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: None)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    monkeypatch.delenv(LOCAL_RUNNER_VARIABLE, raising=False)
    monkeypatch.setattr(
        "livery.workshop._proved.current_platform",
        lambda leg="": type("P", (), {"os_family": "linux"})(),
    )

    # 1. Local default on Linux: skips gpu (optional) and coreml (macos), prints notice.
    _run_step(PhaseContext(root=root, packages=(pkg,)))
    out = capsys.readouterr().out
    assert len(calls) == 1
    assert calls[0][1]["selection"] == {
        "packages/ml": ("packages/ml/tests/test_cpu.py",)
    }
    assert "skips 2 routed test file(s) on this host" in out

    # 2. Local with FM_RUNNER=linux-gpu: runs ONLY gpu/test_cuda.py.
    calls.clear()
    monkeypatch.setenv(LOCAL_RUNNER_VARIABLE, "linux-gpu")
    _run_step(PhaseContext(root=root, packages=(pkg,)))
    assert len(calls) == 1
    assert calls[0][1]["selection"] == {
        "packages/ml": ("packages/ml/tests/gpu/test_cuda.py",)
    }

    # 3. Local with explicit ctx.tests path does NOT drop the requested GPU test.
    calls.clear()
    monkeypatch.delenv(LOCAL_RUNNER_VARIABLE, raising=False)
    _run_step(
        PhaseContext(
            root=root,
            packages=(pkg,),
            tests={"packages/ml": ("packages/ml/tests/gpu/test_cuda.py",)},
        )
    )
    assert len(calls) == 1
    assert calls[0][1]["selection"] == {
        "packages/ml": ("packages/ml/tests/gpu/test_cuda.py",)
    }

    # 4. Local with explicit CLI argument (-- packages/ml/tests/gpu/test_cuda.py)
    #    does NOT drop even a GPU-only package!
    root2, gpu_only = _make_routed_workspace(
        tmp_path / "cli_gpu", with_cpu=False, with_gpu=True, with_coreml=False
    )
    calls.clear()
    _run_step(
        PhaseContext(
            root=root2,
            packages=(gpu_only,),
            arguments=("-v", "packages/ml/tests/gpu/test_cuda.py::test_cuda"),
        )
    )
    assert len(calls) == 1
    assert calls[0][1]["packages"] == (gpu_only,)

    # 5. A positional argument that names no file leaves the routes in force.
    calls.clear()
    _run_step(
        PhaseContext(root=root, packages=(pkg,), arguments=("-k", "nonexistent_expr"))
    )
    assert calls[0][1]["selection"] == {
        "packages/ml": ("packages/ml/tests/test_cpu.py",)
    }
