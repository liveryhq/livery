"""Pinning tests for Phase A3: gate record, verified record, stamp, and leg_plan.

Every property here must keep passing when Part B replaces the local gate
record, the CI verified record, the stamp, and ``leg_plan`` with the
unified record-by-unit.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.workshop import _ci_context, _gate_record, _metrics, _verified
from livery.workshop._ci_context import state_store
from workshop_seeds import Seeds, _seed_home, pushed, seed_copier  # noqa: F401

RUN = _ci_context.RunContext("gitea", "2001", "push", "refs/heads/main")
UBUNTU = "check-ubuntu-latest-3.14"
WINDOWS = "check-windows-latest-3.14"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def work(seeds: Seeds) -> Path:
    """A clone of a bare origin, one commit on main, pushed."""
    return seeds("pushed", pushed) / "work"


@pytest.fixture(autouse=True)
def _in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GITHUB_EVENT_PATH", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", RUN.run_id)


def _commit(work: Path, relative: str, content: str, message: str) -> str:
    target = work / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(work, "add", relative)
    _git(work, "commit", "-q", "-m", message)
    return _verified.tree_id(work)


def _metrics_row(
    run_id: str,
    *,
    scope: str,
    packages: list[str] | None = None,
    base_tree: str = "",
    leg: str = UBUNTU,
) -> dict[str, Any]:
    return {
        "schema": _metrics.SCHEMA,
        "run": run_id,
        "jobs": {
            "check (ubuntu-latest, 3.14)": {
                "scope": {
                    "scope": scope,
                    "packages": packages or [],
                    "leg": leg,
                    "base_tree": base_tree,
                }
            }
        },
    }


def test_pin_exact_proved_tree_runs_nothing(work: Path) -> None:
    # P1: once a tree is recorded proved green, plan() reports mode == "proved".
    tree = _verified.tree_id(work)
    _gate_record.remember(work, tree=tree, packages=None)
    planned = _gate_record.plan(work)
    assert planned.mode == "proved"
    assert planned.tree == tree


def test_pin_chained_narrowed_proof_promotes_tree_and_narrows_next_delta(
    work: Path,
) -> None:
    # P2: a narrowed step on a proved tree promotes the new tree to proved;
    # a subsequent edit narrows only to the new delta.
    t0 = _verified.tree_id(work)
    _gate_record.remember(work, tree=t0, packages=None)
    t1 = _commit(work, "packages/a/mod.py", "a = 1\n", "feat: a")
    step1 = _gate_record.plan(work)
    assert step1.mode == "step"
    assert step1.base_tree == t0
    assert step1.paths == ("packages/a/mod.py",)

    _gate_record.remember(work, tree=t1, packages=("packages/a",), base_tree=t0)
    assert _gate_record.plan(work).mode == "proved"

    _commit(work, "packages/b/mod.py", "b = 1\n", "feat: b")
    step2 = _gate_record.plan(work)
    assert step2.mode == "step"
    assert step2.base_tree == t1
    assert step2.paths == ("packages/b/mod.py",)


def test_pin_reverted_tree_hits_prior_proof(work: Path) -> None:
    # P3: reverting back to an earlier proved tree hits the prior proof directly.
    t0 = _verified.tree_id(work)
    _gate_record.remember(work, tree=t0, packages=None)
    _commit(work, "packages/a/mod.py", "a = 1\n", "feat: a")
    assert _gate_record.plan(work).mode == "step"
    _git(work, "rm", "-q", "packages/a/mod.py")
    _git(work, "commit", "-q", "-m", "revert: a")
    assert _verified.tree_id(work) == t0
    assert _gate_record.plan(work).mode == "proved"


def test_pin_local_chain_roots_on_ci_verified_without_local_full(work: Path) -> None:
    # P4: with no local full row, the local chain roots on CI's verified record.
    t0 = _verified.tree_id(work)
    sha0 = git.head_sha(work)
    assert _verified.stamp(work, RUN, tree=t0, sha=sha0, legs=(UBUNTU,)) == ""
    assert _gate_record.plan(work).mode == "proved"
    _commit(work, "packages/a/mod.py", "a = 2\n", "feat: a")
    planned = _gate_record.plan(work)
    assert planned.mode == "step"
    assert planned.base_tree == t0
    assert planned.paths == ("packages/a/mod.py",)


def test_pin_stale_or_unproved_tree_falls_back_to_full(work: Path) -> None:
    # P5: with no proved row (or only rows older than MAX_AGE), plan() runs full.
    t0 = _verified.tree_id(work)
    assert _gate_record.plan(work).mode == "full"
    _gate_record.remember(work, tree=t0, packages=None)
    future = datetime.now(UTC) + _gate_record.MAX_AGE + timedelta(minutes=1)
    assert _gate_record.plan(work, now=future).mode == "full"


def test_pin_proof_is_keyed_by_tree_id_not_commit_sha(work: Path) -> None:
    # P6: amending a commit message without changing its tree keeps the proof.
    t0 = _verified.tree_id(work)
    sha0 = git.head_sha(work)
    _gate_record.remember(work, tree=t0, packages=None)
    _git(work, "commit", "--amend", "-q", "-m", "reworded commit message")
    assert git.head_sha(work) != sha0
    assert _verified.tree_id(work) == t0
    assert _gate_record.plan(work).mode == "proved"


def test_pin_verified_row_is_per_platform_leg(work: Path) -> None:
    # P7: a verified row stamped for one platform does not prove another platform.
    t0 = _verified.tree_id(work)
    sha0 = git.head_sha(work)
    assert _verified.stamp(work, RUN, tree=t0, sha=sha0, legs=(UBUNTU,)) == ""
    ubuntu_rows, why_u = _verified.proved(work, UBUNTU)
    windows_rows, why_w = _verified.proved(work, WINDOWS)
    assert why_u == "" and t0 in ubuntu_rows
    assert why_w == "" and t0 not in windows_rows


def test_pin_narrowed_stamp_requires_proved_base_tree(work: Path) -> None:
    # P8: a narrowed run stamps only when its base tree is already proved in full.
    t0 = _verified.tree_id(work)
    sha0 = git.head_sha(work)
    t1 = _commit(work, "packages/a/mod.py", "a = 1\n", "feat: a")
    sha1 = git.head_sha(work)
    row = _metrics_row(
        RUN.run_id, scope="affected", packages=["packages/a"], base_tree=t0
    )
    assert (
        git.put(
            state_store(work),
            _metrics.SERIES.ref,
            {_metrics.run_file(RUN.run_id): json.dumps(row)},
            message="metrics",
            ci_only=True,
        )
        == ""
    )
    # Without t0 proved: stamps nothing.
    line = _verified.stamp_from_metrics(work, RUN, sha=sha1)
    assert "no stamp" in line
    assert _verified.record(work, t1) == (None, "")

    # Once t0 is proved on the same leg: the narrowed run stamps t1.
    assert _verified.stamp(work, RUN, tree=t0, sha=sha0, legs=(UBUNTU,)) == ""
    line = _verified.stamp_from_metrics(work, RUN, sha=sha1)
    assert "stamped" in line or t1[:12] in line
    found, why = _verified.record(work, t1)
    assert why == "" and found is not None and UBUNTU in found.legs


def test_pin_verified_stamp_merges_legs_across_skipped_and_full_legs(
    work: Path,
) -> None:
    # P9: when platform A already proved a tree (so A skips as "verified") and
    # platform B runs full on the same tree, stamping records both legs.
    t0 = _verified.tree_id(work)
    sha0 = git.head_sha(work)
    assert _verified.stamp(work, RUN, tree=t0, sha=sha0, legs=(UBUNTU,)) == ""
    run2 = _ci_context.RunContext("gitea", "2002", "push", "refs/heads/main")
    row = {
        "schema": _metrics.SCHEMA,
        "run": run2.run_id,
        "jobs": {
            "check (ubuntu-latest, 3.14)": {
                "scope": {"scope": _verified.VERIFIED, "packages": [], "leg": UBUNTU}
            },
            "check (windows-latest, 3.14)": {
                "scope": {"scope": _verified.FULL, "packages": [], "leg": WINDOWS}
            },
        },
    }
    assert (
        git.put(
            state_store(work),
            _metrics.SERIES.ref,
            {_metrics.run_file(run2.run_id): json.dumps(row)},
            message="metrics",
            ci_only=True,
        )
        == ""
    )
    line = _verified.stamp_from_metrics(work, run2, sha=sha0)
    assert t0[:12] in line and "no stamp" not in line
    found, why = _verified.record(work, t0)
    assert why == "" and found is not None
    assert set(found.legs) == {UBUNTU, WINDOWS}


def test_pin_verified_before_bound_ignores_post_checkout_stamps(work: Path) -> None:
    # P10: record(..., before=T) ignores entries stamped at or after T.
    t0 = _verified.tree_id(work)
    sha0 = git.head_sha(work)
    assert _verified.stamp(work, RUN, tree=t0, sha=sha0, legs=(UBUNTU,)) == ""
    past = datetime.now(UTC) - timedelta(hours=1)
    future = datetime.now(UTC) + timedelta(hours=1)
    assert _verified.record(work, t0, before=past) == (None, "")
    found, why = _verified.record(work, t0, before=future)
    assert why == "" and found is not None


def test_pin_leg_plan_selects_proved_base_and_falls_back_to_merge_base(
    work: Path,
) -> None:
    # P11-P14: leg_plan falls back to merge-base when unproved, steps from the
    # proved base once stamped on this leg, and keeps another leg on merge-base.
    t0 = _verified.tree_id(work)
    sha0 = git.head_sha(work)
    _git(work, "checkout", "-q", "-b", "feat/pins")
    _commit(work, "packages/a/mod.py", "a = 1\n", "feat: a")

    unproved = _gate_record.leg_plan(work, base="main", branch="feat/pins", leg=UBUNTU)
    assert unproved.mode == _gate_record.MERGE_BASE
    assert unproved.base_tree == t0
    assert unproved.paths == ("packages/a/mod.py",)

    assert _verified.stamp(work, RUN, tree=t0, sha=sha0, legs=(UBUNTU,)) == ""
    proved_u = _gate_record.leg_plan(work, base="main", branch="feat/pins", leg=UBUNTU)
    assert proved_u.mode == "step"
    assert proved_u.base_tree == t0
    assert proved_u.paths == ("packages/a/mod.py",)

    # Another platform leg with no proof still falls back to merge-base.
    unproved_w = _gate_record.leg_plan(
        work, base="main", branch="feat/pins", leg=WINDOWS
    )
    assert unproved_w.mode == _gate_record.MERGE_BASE
