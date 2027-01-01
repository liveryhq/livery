"""Tests verifying pytest shards consume RunPlan without re-fetching refs."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery import git
from livery.extensions.pytest import _runner as pytest_runner
from livery.workshop import _steps as registry
from livery.workshop import discover_packages
from livery.workshop._extensions import declaration, register_declared
from livery.workshop._phases import PhaseContext
from livery.workshop._plan import (
    LegPlan,
    RunPlan,
    write_run_plan,
)
from livery.workshop._proved import ItemSelection, head_tree_id
from livery.workshop._sdk_host import _prepare_unit_step_execution
from livery.workshop_sdk import RunContext


def test_pytest_shard_consumes_run_plan_without_refetching_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """The engine and _runner.run_items read RunPlan without re-fetching."""
    work = tmp_path / "work"
    pkg = work / "packages" / "alpha"
    (pkg / "src").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        'extensions = ["python"]\n\n'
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
        'name = "demo-alpha"\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "demo-alpha"\nversion = "0.1.0"\n', encoding="utf-8"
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
        skip_check=False,
        skip_docs=True,
        legs={"test-ubuntu-latest-3.14": leg_plan},
        shards={"test-ubuntu-latest-3.14": 1},
    )
    write_run_plan(work, run_plan)

    def _forbid(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("shard must not re-fetch")

    monkeypatch.setattr("livery.workshop._shard.read_durations", _forbid)
    monkeypatch.setattr("livery.workshop._proved.shadow_select_items", _forbid)
    monkeypatch.setattr("livery.workshop._proved.active_escaped_packages", _forbid)
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: run)
    monkeypatch.setattr(pytest_runner, "ci_run", lambda: run)

    packages = discover_packages(work)
    alpha = next(p for p in packages if p.path == "packages/alpha")
    ctx = PhaseContext(root=work, packages=packages, trigger="pull-request")
    found = declaration("pytest")
    assert found is not None
    before = registry.snapshot()
    request.addfinalizer(lambda: registry.restore(before))
    register_declared("pytest", found.additions)
    step = registry.step_for("test.pytest")
    _suites, units, state = _prepare_unit_step_execution(ctx, step, (alpha,))
    assert units == ("packages/alpha/tests/test_alpha.py",)
    assert state["durations"] == {"packages/alpha/tests/test_alpha.py": 1.2}

    outcomes = pytest_runner.run_items(
        work,
        ("packages/alpha/tests/test_alpha.py",),
        select=True,
        shadow=True,
        record=False,
    )
    assert len(outcomes) == 1
    assert outcomes[0].verdict == "green"

    # The rest is about which items start, and on what reads, so the item's own
    # pytest process is not started again.
    started: list[str] = []

    def _stand_in(
        root: Path, item: str, scratch: Path, **_known: object
    ) -> pytest_runner.ItemOutcome:
        """Answer green for *item* without a pytest process, noting it started."""
        started.append(item)
        return pytest_runner.ItemOutcome(item, 0, True, "green", "", "", None, 0.01)

    monkeypatch.setattr(pytest_runner, "_run_one_item", _stand_in)

    # ci_item_runner reads RunPlan durations without re-fetching read_durations.
    monkeypatch.setattr("livery.workshop._shard.read_durations", _forbid)
    monkeypatch.setattr(
        pytest_runner, "_record_package_verdicts", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "livery.workshop._proved.record_item_observations", lambda *_a, **_kw: ("", ())
    )
    monkeypatch.setattr(
        "livery.workshop._proved.record_ran_items", lambda *_a, **_kw: None
    )
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("WORKSHOP_TRIGGER", "WORKSHOP_NO_SELECT")
    }
    assert (
        pytest_runner.ci_item_runner(
            dirs=("packages/alpha/tests",),
            root=work,
            env=clean_env,
            serial=True,
        )
        == []
    )

    # Fallback branches when RunPlan exists but lacks loaded durations / selection.
    fallback_leg = LegPlan(
        leg="test-ubuntu-latest-3.14",
        runner="ubuntu-latest",
        version="3.14",
        shards=1,
        scope="affected",
        packages=("packages/alpha",),
        skip_units=(),
        selected_items={},
        skipped_fingerprints={},
        durations={},
        duration_head=0.0,
        duration_rows=(),
        durations_loaded=False,
    )
    fallback_plan = RunPlan(
        tree=tree,
        run_id="p2-pytest-shard-1",
        scope="affected",
        tier="affected",
        reason="",
        skip_check=False,
        skip_docs=True,
        legs={"test-ubuntu-latest-3.14": fallback_leg},
        shards={"test-ubuntu-latest-3.14": 1},
    )
    write_run_plan(work, fallback_plan)
    monkeypatch.setattr(
        "livery.workshop._proved.shadow_select_items",
        lambda *_a, **_kw: (
            ItemSelection(
                selected=("packages/alpha/tests/test_alpha.py",),
                skipped=(),
                reasons={"packages/alpha/tests/test_alpha.py": "unproved"},
            ),
            "",
        ),
    )
    monkeypatch.setattr(
        "livery.workshop._proved.active_escaped_packages",
        lambda *_a, **_kw: (frozenset(), ""),
    )
    monkeypatch.setattr(
        "livery.workshop._shard.read_durations", lambda *_a, **_kw: ({}, 0.0, (), "")
    )
    monkeypatch.setattr(
        "livery.workshop._proved.shadow_select_items",
        lambda *_a, **_kw: (
            ItemSelection(
                selected=("packages/alpha/tests/test_alpha.py",),
                skipped=(),
                reasons={"packages/alpha/tests/test_alpha.py": "unproved"},
            ),
            "",
        ),
    )
    assert _prepare_unit_step_execution(ctx, step, (alpha,))[1] == (
        "packages/alpha/tests/test_alpha.py",
    )
    fallback_outcomes = pytest_runner.run_items(
        work,
        ("packages/alpha/tests/test_alpha.py",),
        select=True,
        shadow=True,
        record=False,
    )
    assert len(fallback_outcomes) == 1
    assert fallback_outcomes[0].verdict == "green"
    assert (
        pytest_runner.ci_item_runner(
            dirs=("packages/alpha/tests",),
            root=work,
            env=clean_env,
            serial=True,
        )
        == []
    )
    # Both engine runs and the fallback started the one item, and nothing else.
    assert started == ["packages/alpha/tests/test_alpha.py"] * 3


def test_pytest_per_item_timeout_and_as_completed_streaming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hung item fails fast with exit 124 and workers stream via as_completed."""
    import subprocess

    from livery.footman import Failed

    work = tmp_path / "work"
    pkg = work / "packages" / "alpha"
    (pkg / "src").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n[tests]\nitem-timeout = 42\n',
        encoding="utf-8",
    )
    (pkg / "workshop.toml").write_text('name = "demo-alpha"\n', encoding="utf-8")
    (pkg / "tests" / "test_hang.py").write_text(
        "def test_h(): pass\n", encoding="utf-8"
    )
    (pkg / "tests" / "test_fast.py").write_text(
        "def test_f(): pass\n", encoding="utf-8"
    )

    pkgs = discover_packages(work)
    assert pytest_runner._resolve_item_timeout(work, None, {}) == 42
    assert pytest_runner._resolve_item_timeout(work, pkgs[0], {}) == 42
    (pkg / "workshop.toml").write_text(
        'name = "demo-alpha"\n[tests]\nitem-timeout = 19\n', encoding="utf-8"
    )
    assert pytest_runner._resolve_item_timeout(work, pkgs[0], {}) == 19
    (pkg / "workshop.toml").write_text(
        'name = "demo-alpha"\n[tests]\nitem-timeout = 0\n', encoding="utf-8"
    )
    with pytest.raises(Failed, match="item-timeout"):
        pytest_runner._resolve_item_timeout(work, pkgs[0], {})
    (pkg / "workshop.toml").write_text('name = "demo-alpha"\n', encoding="utf-8")
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n[tests]\nitem-timeout = 0\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="item-timeout"):
        pytest_runner._resolve_item_timeout(work, None, {})
    (work / "workshop.toml").write_text("not = [valid\n", encoding="utf-8")
    assert (
        pytest_runner._resolve_item_timeout(work, None, {})
        == pytest_runner.DEFAULT_ITEM_TIMEOUT
    )
    assert (
        pytest_runner._resolve_item_timeout(tmp_path / "no_ws", None, {})
        == pytest_runner.DEFAULT_ITEM_TIMEOUT
    )
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n[tests]\nitem-timeout = 42\n',
        encoding="utf-8",
    )
    assert (
        pytest_runner._resolve_item_timeout(
            work, pkgs[0], {"WORKSHOP_PYTEST_ITEM_TIMEOUT": "7"}
        )
        == 7
    )
    for bad in ("0", "-3", "abc"):
        with pytest.raises(Failed, match="WORKSHOP_PYTEST_ITEM_TIMEOUT"):
            pytest_runner._resolve_item_timeout(
                work, pkgs[0], {"WORKSHOP_PYTEST_ITEM_TIMEOUT": bad}
            )

    def _fake_subproc_run(cmd: list[str], **kwargs: Any) -> Any:
        item = cmd[-1]
        assert kwargs.get("timeout") == 5
        if item.endswith("test_hang.py"):
            raise subprocess.TimeoutExpired(
                cmd=cmd, timeout=5, output="partial", stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="1 passed\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_subproc_run)
    monkeypatch.setenv("WORKSHOP_PYTEST_ITEM_TIMEOUT", "5")
    outcomes = pytest_runner.run_items(
        work,
        ("packages/alpha/tests/test_hang.py", "packages/alpha/tests/test_fast.py"),
        max_workers=2,
        select=False,
        shadow=False,
        record=False,
    )
    assert len(outcomes) == 2
    by_item = {o.item: o for o in outcomes}
    hang_out = by_item["packages/alpha/tests/test_hang.py"]
    fast_out = by_item["packages/alpha/tests/test_fast.py"]
    assert hang_out.verdict == "red"
    assert hang_out.code == pytest_runner.EXIT_ITEM_TIMEOUT
    assert "pytest item timed out after 5s" in hang_out.stderr
    assert fast_out.verdict == "green"
