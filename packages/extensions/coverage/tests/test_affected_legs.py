"""The scope an affected leg's gate leaves for the coverage leg."""

from __future__ import annotations

from pathlib import Path

import pytest

from extensions_coverage_host import (
    _bind_coverage_sdk_host as _bind_coverage_sdk_host,
)
from extensions_coverage_steps import python_steps_fixture  # noqa: F401
from livery.workshop import (
    _proved as workshop_proved,
)
from livery.workshop import _quality, _steps
from livery.workshop._scope import leg_scope
from livery.workshop_sdk import LegScope, Package, RunContext


def _root(tmp_path: Path, ci: str, listed: str = "[]") -> Path:
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "workshop.toml").write_text(
        f'[workspace]\nextensions = {listed}\n\n[forge]\nkind = "gitea"\n\n[ci]\n{ci}'
    )
    return tmp_path


def _run(event: str, base: str, leg: str = "check-a") -> RunContext:
    return RunContext("gitea", "7", event, "refs/pull/3/merge", "a" * 40, base, leg=leg)


def _member(root: Path, name: str, *, suite: bool = True) -> Package:
    directory = root / "packages" / name
    directory.mkdir(parents=True)
    (directory / "workshop.toml").write_text(f'name = "livery-{name}"\n')
    if suite:
        (directory / "tests").mkdir()
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"livery-{name}",
        depends=(),
        extensions=("python",),
    )


def _mock_proved_decision(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    packages: tuple[Package, ...],
    running_targets: tuple[str, ...],
    *,
    proved_units: frozenset[str] = frozenset({"test.fake@packages/y"}),
) -> None:
    """Mock `_quality._proved_decision` with *running_targets* as running test units."""
    rec = _steps.StepRecord(
        step="fake",
        phase="test",
        run=lambda _ctx: None,
        scope=_steps.PACKAGE,
    )
    decision = workshop_proved.UnitDecision(
        proved=proved_units,
        running=tuple((rec, tgt, "changed") for tgt in running_targets),
    )
    plat = workshop_proved.Platform(os="Linux", image="img", python="3.14.0")
    monkeypatch.setattr(
        "livery.workshop._quality._candidate_units",
        lambda ctx: [(rec, p.path) for p in packages],
    )
    monkeypatch.setattr(
        "livery.workshop._quality._proved_decision",
        lambda *a, **kw: (_quality._context(), decision, plat),
    )


def test_a_gate_runs_what_the_decision_says_and_its_scope_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path, "affected-legs = true\n")
    x, y, z = _member(root, "x"), _member(root, "y"), _member(root, "z")
    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: root)
    monkeypatch.setattr("livery.workshop._quality._packages", lambda: (x, y, z))
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context",
        lambda environ=None: _run("pull_request", "main"),
    )
    _mock_proved_decision(monkeypatch, root, (x, y, z), ("packages/x",))
    walked_skip: list[frozenset[str]] = []
    monkeypatch.setattr(
        "livery.workshop._quality.walk",
        lambda ctx, *, skip_units=frozenset(), **_rest: walked_skip.append(
            frozenset(skip_units)
        ),
    )
    _quality.check()
    out = capsys.readouterr().out
    assert walked_skip == [frozenset({"test.fake@packages/y"})]
    assert "running 1 unit(s)" in out
    marker = leg_scope(root)
    assert marker == LegScope("affected", ("packages/x",), "check-a")


# --- the workspace's own tests, a unit of the engine ---------------------------


def test_a_workspace_tests_change_narrows_to_that_unit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    python_steps: object,
) -> None:
    from livery.workshop._packages import workspace_suite

    # The root lists python, so a test step naming python runs its own
    # tests, which hold the root's set.
    root = _root(tmp_path, "affected-legs = true\n", '["python"]')
    x, y = _member(root, "x"), _member(root, "y")
    (root / "tests").mkdir()
    unit = workspace_suite(root)
    assert unit is not None
    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: root)
    monkeypatch.setattr("livery.workshop._quality._packages", lambda: (x, y))
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context",
        lambda environ=None: _run("pull_request", "main"),
    )
    _mock_proved_decision(monkeypatch, root, (x, y, unit), ("tests",))
    monkeypatch.setattr(
        "livery.workshop._proved.proved_unit_keys",
        lambda root, ps, ts, **_kw: dict.fromkeys(ts, ""),
    )
    walked: list[frozenset[str]] = []
    monkeypatch.setattr(
        "livery.workshop._quality.walk",
        lambda ctx, *, skip_units=frozenset(), **_rest: walked.append(
            frozenset(skip_units)
        ),
    )
    _quality.check()
    assert len(walked) == 1
    assert leg_scope(root) == LegScope("affected", ("tests",), "check-a")


# --- a proved tree measures what main's record cannot supply ------------------


# --- what a leg brings from the store ------------------------------------------
