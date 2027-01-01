"""End-to-end test of generic ProvedTree.ratchet_series coverage auto-ratcheting."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from extensions_coverage_host import (
    _bind_coverage_sdk_host as _bind_coverage_sdk_host,
)
from livery import git
from livery.extensions.coverage._marks import SERIES as MARKS
from livery.extensions.coverage._marks import MarkUpdate, marks, write_marks
from livery.workshop._ci_context import state_store
from livery.workshop._proved import (
    head_tree_id,
    leave_ratchet_series,
    promote_proved_tree_to_main,
    read_proved_tree,
    read_ratchet_series,
    stamp_proved_tree,
)


def test_generic_ratchet_series_promotes_coverage_marks_to_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ratchet candidates spooled on a PR/queue tree raise coverage/marks on main."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "--initial-branch=main", str(origin)],
        check=True,
        capture_output=True,
    )
    root = tmp_path / "work"
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(root)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.name", "Test"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "commit.gpgsign", "false"],
        check=True,
        capture_output=True,
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["coverage"]\n\n'
        '[forge]\nkind = "gitea"\nowner = "owner"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "-C", str(root), "add", "workshop.toml"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "commit", "-q", "-m", "add workshop.toml"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "push", "-q", "-u", "origin", "main"],
        check=True,
        capture_output=True,
    )
    tree_id = head_tree_id(root)
    assert tree_id

    # Seed existing marks at 80.0% and 75.0% on origin.
    store = state_store(root)
    err = write_marks(
        root,
        [
            MarkUpdate("packages/demo", 80.0, "first", "run-1"),
            MarkUpdate("packages/other", 75.0, "first", "run-1"),
        ],
    )
    assert err == ""
    before, why = marks(root)
    assert why == "" and before is not None
    assert before["packages/demo"].value == 80.0
    assert before["packages/other"].value == 75.0

    # Simulate coverage._union leaving a higher auto-ratchet candidate (92.5%)
    # and a within-epsilon candidate (75.2% with epsilon=0.5 for a package at 75.0%).
    leave_ratchet_series(
        root,
        MARKS.name,
        {
            git.slug("packages/demo"): {
                "package": "packages/demo",
                "value": 92.5,
                "kind": "ratchet",
                "by": "run 42",
                "reason": "",
                "epsilon": 0.5,
            },
            git.slug("packages/other"): {
                "package": "packages/other",
                "value": 75.2,
                "kind": "ratchet",
                "by": "run 42",
                "reason": "",
                "epsilon": 0.5,
            },
        },
    )
    spooled = read_ratchet_series(root)
    assert MARKS.name in spooled

    # Persist onto ProvedTree and verify round-trip serialization.
    sha = git.head_sha(root)
    stamp_err = stamp_proved_tree(
        root,
        tree_id=tree_id,
        branch="feat",
        run_id="42",
        sha=sha,
        legs=("test-ubuntu-latest-3.14",),
        ratchet_series=spooled,
        store=store,
    )
    assert stamp_err == ""
    loaded, why = read_proved_tree(root, tree_id, store=store)
    assert why == "" and loaded is not None
    assert loaded.ratchet_series == spooled

    # Promote the proved tree to main: packages/demo raises to 92.5%,
    # packages/other stays at 75.0% (never ratchets downward!).
    ok, promote_why = promote_proved_tree_to_main(
        root,
        loaded,
        expected_legs=("test-ubuntu-latest-3.14",),
        store=store,
    )
    assert ok is True, promote_why
    after, why = marks(root)
    assert why == "" and after is not None
    assert after["packages/demo"].value == 92.5
    assert after["packages/other"].value == 75.0


def test_leave_ratchet_candidates_and_union_plan_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover run_legs base skip, _leave_ratchet_candidates, and plan edge branches."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from livery.extensions.coverage import _floors, _marks, _record, _union
    from livery.footman import Failed
    from livery.workshop._degrade import DegradedRunner
    from livery.workshop._shard import NarrowedPlan
    from livery.workshop_sdk import Package, RunContext

    root = tmp_path / "ws"
    (root / ".workshop" / "run-legs" / "base").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["coverage"]\n[ci]\nrunners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    run_empty_id = RunContext(
        forge="github",
        run_id="",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_sha="a" * 40,
    )
    legs, why = _record.run_legs(root, run_empty_id)
    assert legs == [] and why == ""

    # _platform_neutral_planned_legs when read_shard_plan fails or is empty.
    run_99 = RunContext(
        forge="github",
        run_id="99",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_sha="a" * 40,
    )
    monkeypatch.setattr("livery.workshop._proved.head_tree_id", lambda _r: "t1")
    monkeypatch.setattr(
        "livery.workshop._shard.read_narrowed_plan",
        lambda _r, _id: (
            NarrowedPlan(tree="t1", tier="platform-neutral", skip_check=False),
            "",
        ),
    )
    monkeypatch.setattr(
        "livery.workshop._shard.read_shard_plan", lambda _r, _id: ({}, "bad")
    )
    assert _union._platform_neutral_planned_legs(root, run_99) is None

    # expected_legs when degraded_names removes all due legs (kept == []).
    exp = datetime.now(UTC) + timedelta(hours=1)
    monkeypatch.setattr(
        "livery.workshop._degrade.active_degraded_runners",
        lambda _r: (DegradedRunner("ubuntu-latest", exp),),
    )
    monkeypatch.setattr(
        "livery.workshop._shard.read_degraded_runners", lambda *_a, **_k: ((), "")
    )
    monkeypatch.setattr("livery.workshop._pythons.python_matrix", lambda _r: ["3.14"])
    _every, due = _union.expected_legs(root, run_empty_id)
    assert due == ["test-ubuntu-latest-3.14"]

    # combine_union() with empty legs & empty run_id, and narrowed tree mismatch.
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: run_empty_id)
    monkeypatch.setattr(_record, "run_legs", lambda _r, _run: ([], ""))
    with pytest.raises(Failed, match="no check leg left its parts"):
        _union.combine_union(root, ())

    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: run_99)
    monkeypatch.setattr(
        "livery.workshop._shard.read_verified_plan", lambda _r, _id: (None, "")
    )
    monkeypatch.setattr(
        "livery.workshop._shard.read_narrowed_plan",
        lambda _r, _id: (
            NarrowedPlan(
                tree="other-tree", tier="docs-only", skip_check=True, jobs=("base",)
            ),
            "",
        ),
    )
    with pytest.raises(Failed, match="no check leg left its parts"):
        _union.combine_union(root, ())

    monkeypatch.setattr(
        "livery.workshop._shard.read_narrowed_plan",
        lambda _r, _id: (
            NarrowedPlan(
                tree="t1",
                tier="platform-neutral",
                skip_check=False,
                jobs=("base",),
            ),
            "",
        ),
    )
    assert _union.combine_union(root, ()) == ()

    monkeypatch.setattr(
        "livery.workshop._shard.read_narrowed_plan",
        lambda _r, _id: (
            NarrowedPlan(
                tree="t1",
                tier="platform-neutral",
                skip_check=False,
                jobs=("base", "test (ubuntu-latest, 3.14)"),
            ),
            "",
        ),
    )
    with pytest.raises(Failed, match="no check leg left its parts"):
        _union.combine_union(root, ())

    # combine_union() with non-empty legs and empty run_id (419->424).
    fake_leg = _record.Leg(
        "test-ubuntu-latest-3.14", "test-ubuntu-latest-3.14", "full", (), {}
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: run_empty_id)
    monkeypatch.setattr(_record, "run_legs", lambda _r, _run: ([fake_leg], ""))
    assert _union.combine_union(root, ()) == ()

    # _leave_ratchet_candidates across every policy/measurement/mark/candidate branch.
    pkg_bad = Package(
        directory=root / "packages/bad", path="packages/bad", name="bad", depends=()
    )
    pkg_off = Package(
        directory=root / "packages/off", path="packages/off", name="off", depends=()
    )
    pkg_miss = Package(
        directory=root / "packages/miss", path="packages/miss", name="miss", depends=()
    )
    pkg_low = Package(
        directory=root / "packages/low", path="packages/low", name="low", depends=()
    )
    pkg_up = Package(
        directory=root / "packages/up", path="packages/up", name="up", depends=()
    )
    pkg_first = Package(
        directory=root / "packages/first",
        path="packages/first",
        name="first",
        depends=(),
    )

    def _fake_policy(pkg: Package, **_known: object) -> _floors.FloorPolicy | None:
        if pkg.name == "bad":
            raise RuntimeError("bad contract")
        if pkg.name == "off":
            return _floors.FloorPolicy(
                floor=80.0, ratchet=False, epsilon=0.5, required=True
            )
        return _floors.FloorPolicy(floor=None, ratchet=True, epsilon=0.5, required=True)

    monkeypatch.setattr(_floors, "coverage_policy", _fake_policy)
    # No ratcheted packages -> early return.
    _union._leave_ratchet_candidates(root, run_99, (pkg_bad, pkg_off))

    # _measured_files raising -> early return.
    def _boom(*_a: object) -> object:
        raise RuntimeError("no coverage file")

    # A root contract that cannot be read -> early return, before any policy.
    asked: list[object] = []
    with monkeypatch.context() as unreadable:
        unreadable.setattr(_floors, "root_contract_of", _boom)
        unreadable.setattr(
            _floors, "coverage_policy", lambda pkg, **_known: asked.append(pkg)
        )
        _union._leave_ratchet_candidates(root, run_99, (pkg_up,))
    assert asked == []

    monkeypatch.setattr(_floors, "_measured_files", _boom)
    _union._leave_ratchet_candidates(root, run_99, (pkg_up,))

    # marks() returning None -> early return.
    monkeypatch.setattr(_floors, "_measured_files", lambda _r, _p: ({}, {}))
    monkeypatch.setattr(
        _floors,
        "package_figures",
        lambda _r, _f, _u, _p: {
            "packages/low": SimpleNamespace(percent=75.0),
            "packages/up": SimpleNamespace(percent=95.0),
            "packages/first": SimpleNamespace(percent=88.0),
        },
    )
    monkeypatch.setattr(_marks, "marks", lambda _r: (None, "store err"))
    _union._leave_ratchet_candidates(root, run_99, (pkg_up,))

    # Non-raising candidate only -> does not call leave_ratchet_series.
    spooled_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        _marks,
        "marks",
        lambda _r: (
            {
                "packages/low": _marks.Mark(
                    "packages/low", 80.0, "first", "r1", "", "2026-12-20T00:00:00Z"
                ),
                "packages/up": _marks.Mark(
                    "packages/up", 80.0, "first", "r1", "", "2026-12-20T00:00:00Z"
                ),
            },
            "",
        ),
    )
    monkeypatch.setattr(
        "livery.workshop._proved.leave_ratchet_series",
        lambda _r, _s, cands: spooled_calls.append(dict(cands)),
    )
    _union._leave_ratchet_candidates(root, run_99, (pkg_miss, pkg_low))
    assert spooled_calls == []

    # Raising + first candidates -> calls leave_ratchet_series!
    _union._leave_ratchet_candidates(
        root, run_99, (pkg_bad, pkg_off, pkg_miss, pkg_low, pkg_up, pkg_first)
    )
    assert len(spooled_calls) == 1
    assert "packages-up" in spooled_calls[0]
    assert "packages-first" in spooled_calls[0]
