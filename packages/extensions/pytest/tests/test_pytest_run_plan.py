"""Tests verifying pytest shards consume RunPlan without re-fetching refs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.extensions.pytest import _runner as pytest_runner
from livery.extensions.pytest import _slice as pytest_slice
from livery.workshop import (
    LegPlan,
    RunContext,
    RunPlan,
    discover_packages,
    head_tree_id,
)
from livery.workshop._phases import PhaseContext
from livery.workshop._plan import write_run_plan


def test_pytest_shard_consumes_run_plan_without_refetching_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_slice.share and _runner.run_items read RunPlan without re-fetching."""
    work = tmp_path / "work"
    pkg = work / "packages" / "alpha"
    (pkg / "src").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n\n"
        "[ci]\n"
        'runners = ["ubuntu-latest"]\n'
        'python-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    (pkg / "workshop.toml").write_text(
        'name = "demo-alpha"\nextensions = []\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    (pkg / "src" / "alpha.py").write_text("VALUE = 'alpha'\n", encoding="utf-8")
    (pkg / "tests" / "test_alpha.py").write_text(
        "def test_alpha() -> None:\n    assert True\n", encoding="utf-8"
    )
    git.run(work, "init", "-b", "main")
    git.run(work, "config", "user.name", "Test User")
    git.run(work, "config", "user.email", "test@example.com")
    git.run(work, "config", "commit.gpgsign", "false")
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")

    tree = head_tree_id(work)
    run = RunContext(
        forge="github",
        run_id="p2-pytest-shard-1",
        event="pull_request",
        ref="refs/pull/5/merge",
        head_sha=git.head_sha(work),
        leg="test-ubuntu-latest-3.14",
    )
    leg_plan = LegPlan(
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
    run_plan = RunPlan(
        tree=tree,
        run_id="p2-pytest-shard-1",
        scope="affected",
        tier="affected",
        reason="",
        run_static=True,
        run_docs=False,
        run_test=True,
        skip_check=False,
        skip_docs=True,
        legs={"test-ubuntu-latest-3.14": leg_plan},
        shards={"test-ubuntu-latest-3.14": 1},
    )
    write_run_plan(work, run_plan)

    def _forbid(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("shard must not re-fetch")

    monkeypatch.setattr(pytest_slice, "read_durations", _forbid)
    monkeypatch.setattr(pytest_runner, "shadow_select_items", _forbid)
    monkeypatch.setattr(pytest_runner, "active_escaped_packages", _forbid)
    monkeypatch.setattr(pytest_slice, "ci_run", lambda: run)
    monkeypatch.setattr(pytest_runner, "ci_run", lambda: run)

    packages = discover_packages(work)
    alpha = next(p for p in packages if p.path == "packages/alpha")
    ctx = PhaseContext(root=work, packages=packages, trigger="pull-request")
    shared = pytest_slice.share(ctx, (alpha,), step="test.pytest")
    assert shared["packages/alpha"] == ("packages/alpha/tests/test_alpha.py",)

    outcomes = pytest_runner.run_items(
        work,
        ("packages/alpha/tests/test_alpha.py",),
        select=True,
        shadow=True,
        record=False,
    )
    assert len(outcomes) == 1
    assert outcomes[0].verdict == "green"
