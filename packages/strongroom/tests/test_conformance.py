"""Conformance runner for `packages/strongroom/spec/conformance/*.json`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from livery.strongroom.testing import (
    CONFORMANCE_DIR,
    Scenario,
    load_scenarios,
    run_scenario,
)

SCENARIOS = load_scenarios()


@pytest.mark.parametrize(
    "scenario",
    SCENARIOS,
    ids=[f"{s.suite}:{s.name}" for s in SCENARIOS],
)
def test_conformance_scenario(scenario: Scenario, tmp_path: Path) -> None:
    run_scenario(scenario, tmp_path)


def test_run_scenario_refusal_branches(tmp_path: Path) -> None:
    def _make(name: str, steps: list[dict[str, Any]]) -> Scenario:
        return Scenario(
            suite="test",
            name=name,
            data={"policy": {"mutation": "volatile"}, "steps": steps},
        )

    for idx, step in enumerate(
        [
            {"op": "set", "key": "a", "blob": "b", "expect_error": "WriteOnceRefused"},
            {
                "op": "set_version",
                "key": "a",
                "tree_blob": "t",
                "expect_error": "NotFastForward",
            },
            {"op": "delete", "key": "a", "expect_error": "RefProtected"},
            {"op": "get", "key": "a", "expect_error": "RefConflict"},
        ]
    ):
        with pytest.raises(AssertionError) as exc_info:
            run_scenario(_make(f"miss_{idx}", [step]), tmp_path / f"s_{idx}")
        assert str(exc_info.value)

    with pytest.raises(AssertionError) as exc_info:
        run_scenario(_make("bad_op", [{"op": "bogus"}]), tmp_path / "s_bad")
    assert str(exc_info.value)


def test_bundled_conformance_matches_spec() -> None:
    spec_dir = Path(__file__).resolve().parents[1] / "spec" / "conformance"
    spec_files = {
        p.name: p.read_text(encoding="utf-8") for p in spec_dir.glob("*.json")
    }
    wheel_files = {
        p.name: p.read_text(encoding="utf-8") for p in CONFORMANCE_DIR.glob("*.json")
    }
    assert SCENARIOS
    assert wheel_files == spec_files
