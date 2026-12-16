"""Phase C7 tests: shards follow the selection, ci.legs planner, fold plan, timings."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
import yaml

import livery.footman as footman
from livery import git
from livery.forge import Job, Repository, Run
from livery.workshop import _fold, _legs, _metrics, _proved, _shard
from livery.workshop._ci_context import RunContext
from livery.workshop._ci_generate import generate
from livery.workshop._packages import Package

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**_GIT_ENV, "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"},
    )
    return proc.stdout.strip()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_workspace_with_remote(
    tmp_path: Path,
    *,
    num_items: int = 20,
    shared_count: int = 5,
    selection: str = "on",
) -> tuple[Path, git.StateStore, str]:
    """Create a sharded workspace cloned from a bare remote with alpha package."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")

    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(bare), str(work))
    _git(work, "checkout", "-q", "-b", "main")
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["pytest", "python"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'pull-request-runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n'
        'shards = { "macos-latest" = 2, "windows-latest" = 4 }\n'
        "affected-legs = true\n"
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n'
    )
    pkg = work / "packages" / "alpha"
    (pkg / "src" / "alpha").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-alpha"\n'
        f'[tests]\nselection = "{selection}"\n'
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "demo-alpha"\nversion = "0.1.0"\n'
    )
    (pkg / "src" / "alpha" / "__init__.py").write_text("")
    (pkg / "src" / "alpha" / "shared.py").write_text("VALUE = 1\n")
    (pkg / "src" / "alpha" / "other.py").write_text("OTHER = 1\n")
    for idx in range(1, num_items + 1):
        mod = "shared" if idx <= shared_count else "other"
        (pkg / "tests" / f"test_{idx:02d}.py").write_text(
            f"from alpha.{mod} import *\n\n"
            f"def test_item_{idx:02d}():\n    assert True\n"
        )
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "seed workspace")
    _git(work, "push", "-q", "-u", "origin", "main")
    sha = _git(work, "rev-parse", "HEAD")
    store = git.StateStore(
        work,
        in_ci=True,
        identity=git.tool_identity("fm"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
        prog="fm",
    )
    return work, store, sha


# --- 1. Refusal-first and unit tests for shards_for_selection ----------------


def test_shards_for_selection_refuses_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="at least one shard"):
        _shard.shards_for_selection(["a"], ["a"], {}, max_shards=0)
    with pytest.raises(ValueError, match="non-negative"):
        _shard.shards_for_selection(["a"], ["a"], {}, max_shards=2, fixed=-1.0)
    with pytest.raises(ValueError, match="non-negative"):
        _shard.shards_for_selection(["a"], ["a"], {}, max_shards=2, other=-1.0)
    with pytest.raises(ValueError, match="non-negative"):
        _shard.shards_for_selection(["a"], ["a"], {}, max_shards=2, speed=-1.0)


def test_shards_for_selection_five_items_needs_one_shard() -> None:
    all_items = [f"packages/a/tests/test_{i:03d}.py" for i in range(100)]
    five = all_items[:5]
    durations = dict.fromkeys(all_items, 5.0)
    # With a balance Reading (typical Windows runner F=60, O=30, p=3.5).
    assert (
        _shard.shards_for_selection(
            five,
            all_items,
            durations,
            max_shards=4,
            fixed=60.0,
            other=30.0,
            speed=3.5,
        )
        == 1
    )
    # With durations alone (no Reading): 25s <= MIN_SHARD_SECONDS -> 1 shard.
    assert _shard.shards_for_selection(five, all_items, durations, max_shards=4) == 1
    # Cold store (no durations and no Reading): 5/100 -> 1 shard.
    assert _shard.shards_for_selection(five, all_items, {}, max_shards=4) == 1
    # Zero or one selected item always needs 1 shard.
    assert _shard.shards_for_selection([], all_items, durations, max_shards=4) == 1
    assert (
        _shard.shards_for_selection(all_items[:1], all_items, durations, max_shards=4)
        == 1
    )


def test_shards_for_selection_scales_up_for_heavy_and_full_selections() -> None:
    all_items = [f"packages/a/tests/test_{i:03d}.py" for i in range(100)]
    durations = dict.fromkeys(all_items, 14.0)
    # Full un-narrowed selection preserves configured max_shards.
    assert (
        _shard.shards_for_selection(
            all_items,
            all_items,
            durations,
            max_shards=4,
            fixed=60.0,
            other=30.0,
            speed=3.5,
        )
        == 4
    )
    # Half suite (50 items * 14s = 700s; S/p = 200s):
    # wall(1) = 60 + 230 = 290, wall(2) = 60 + 115 = 175 (saves 115 >= 60),
    # wall(3) = 60 + 76.7 = 136.7 (saves 38.3 < 60) -> 2 shards.
    assert (
        _shard.shards_for_selection(
            all_items[:50],
            all_items,
            durations,
            max_shards=4,
            fixed=60.0,
            other=30.0,
            speed=3.5,
        )
        == 2
    )
    # Durations-only fallback without Reading: 50% of 4 -> 2 shards.
    assert (
        _shard.shards_for_selection(all_items[:50], all_items, durations, max_shards=4)
        == 2
    )
    # Max shards of 1 always returns 1.
    assert (
        _shard.shards_for_selection(all_items, all_items, durations, max_shards=1) == 1
    )


def test_read_shard_plan_refuses_corrupt_records(tmp_path: Path) -> None:
    work, store, _sha = _make_workspace_with_remote(tmp_path)
    # Absent plan reads as (None, "").
    assert _shard.read_shard_plan(work, "901", store=store) == (None, "")
    # Corrupt non-dict shards field refuses cleanly.
    assert (
        _shard.PLANS.series("902").put(
            store,
            {_shard.PLAN_FILE: {"schema": 1, "shards": "bad"}},
            message="corrupt plan",
        )
        == ""
    )
    counts, why = _shard.read_shard_plan(work, "902", store=store)
    assert counts is None
    assert "carries no shards map" in why
    # Zero shard count refuses cleanly.
    assert (
        _shard.PLANS.series("903").put(
            store,
            {_shard.PLAN_FILE: {"schema": 1, "shards": {"check-a-3.14": 0}}},
            message="zero shard",
        )
        == ""
    )
    counts, why = _shard.read_shard_plan(work, "903", store=store)
    assert counts is None
    assert "invalid shard count" in why


# --- 2. Workflow rendering for dynamic legs job ------------------------------


@pytest.mark.parametrize("kind", ("github", "gitea"))
def test_sharded_workspace_with_selection_on_renders_dynamic_legs_job(
    tmp_path: Path, kind: str
) -> None:
    root = tmp_path / kind
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n[forge]\n"
        f'kind = "{kind}"\nowner = "acme"\n\n[ci]\n'
        'runners = ["ubuntu-latest", "windows-latest"]\n'
        'pull-request-runners = ["ubuntu-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n'
        'shards = { "windows-latest" = 4 }\n'
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n'
    )
    pkg = root / "packages" / "alpha"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'extensions = []\nname = "demo-alpha"\n[tests]\nselection = "on"\n'
    )
    rendered = generate(root)[f".{kind}/workflows/ci.yml"]
    doc = yaml.safe_load(rendered)
    jobs = doc["jobs"]
    if kind == "github":
        assert list(jobs)[:2] == ["legs", "check"]
        assert jobs["legs"]["outputs"] == {
            "matrix": "${{ steps.legs.outputs.matrix }}",
            "skip_check": "${{ steps.legs.outputs.skip_check }}",
            "skip_docs": "${{ steps.legs.outputs.skip_docs }}",
        }
        assert jobs["legs"]["permissions"] == {"contents": "write"}
        run_steps = [str(step.get("run", "")) for step in jobs["legs"]["steps"]]
        assert any(
            'ci.legs --trigger=pull-request --output="$GITHUB_OUTPUT"' in cmd
            for cmd in run_steps
        )
        assert jobs["check"]["if"] == "needs.legs.outputs.skip_check != 'true'"
        assert jobs["check"]["needs"] == ["legs"]
        assert jobs["gate"]["needs"][:2] == ["legs", "check"]
        assert (
            jobs["check"]["strategy"]["matrix"]
            == "${{ fromJSON(needs.legs.outputs.matrix) }}"
        )
    else:
        assert "legs" not in jobs
        assert "fromJSON" not in rendered
        assert "include" in jobs["check"]["strategy"]["matrix"]
        assert jobs["gate"]["needs"] == ["check"]


# --- 3. End-to-end acceptance: 5 items -> 1 shard per platform in ci.timings --


def test_five_selected_items_start_one_shard_per_platform_in_timings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C7 acceptance: 5 selected items start 1 shard per platform in ci.timings."""
    work, store, sha1 = _make_workspace_with_remote(
        tmp_path, num_items=20, shared_count=5, selection="on"
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._legs.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._metrics.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)

    def _lister(suite: Package) -> tuple[str, ...]:
        base = suite.directory / "tests"
        if not base.is_dir():
            return ()
        return tuple(
            sorted(
                f"{suite.path}/tests/{p.name}"
                for p in base.glob("test_*.py")
                if p.is_file()
            )
        )

    from livery.workshop._queries import TEST_ITEMS as _TEST_ITEMS

    monkeypatch.setattr(
        _legs,
        "answer",
        lambda _r, q: {"test.pytest": _lister} if q == _TEST_ITEMS else {},
    )

    # Seed proved green item rows and durations on main for all 3 platforms.
    platforms: tuple[tuple[str, str, str, dict[str, str]], ...] = (
        ("ubuntu-latest", "check-ubuntu-latest-3.14", "Linux", {}),
        ("macos-latest", "check-macos-latest-3.14", "macOS", {}),
        # Include a Windows-only dist to verify cross-platform planning on Linux/macOS.
        (
            "windows-latest",
            "check-windows-latest-3.14",
            "Windows",
            {"colorama": "0.4.6"},
        ),
    )
    shared_path = "packages/alpha/src/alpha/shared.py"
    other_path = "packages/alpha/src/alpha/other.py"
    shared_digest = _sha256_file(work / shared_path)
    other_digest = _sha256_file(work / other_path)

    for _os_label, leg, runner_os, extra_dists in platforms:
        observations: list[_proved.Observation] = []
        durations: dict[str, float] = {}
        for idx in range(1, 21):
            item = f"packages/alpha/tests/test_{idx:02d}.py"
            dep_path = shared_path if idx <= 5 else other_path
            dep_digest = shared_digest if idx <= 5 else other_digest
            read_set = _proved.ItemReadSet(
                files={
                    item: _sha256_file(work / item),
                    dep_path: dep_digest,
                },
                dists=extra_dists,
            )
            observations.append(
                _proved.Observation(
                    step="test.pytest",
                    target=item,
                    verdict=_proved.GREEN,
                    fingerprint=read_set.fingerprint(),
                    platform=_proved.Platform(
                        os=runner_os, image="20261201.1", python="3.14.3"
                    ),
                    run="700",
                    sha=sha1,
                    branch="main",
                    trigger="merge",
                    read_set=read_set,
                )
            )
            durations[item] = 5.0
        assert (
            _proved.write_observations(
                work, observations, base="main", leg=leg, store=store
            )
            == ""
        )
        assert (
            _shard.DURATIONS.series(leg).put(
                store,
                {
                    "00000000000000000700.json": {
                        "run": "700",
                        "items": durations,
                        "head": 10.0,
                    }
                },
                message=f"durations for {leg}",
            )
            == ""
        )

    # Edit shared.py on a feature branch commit -> exactly 5 of 20 items selected.
    (work / shared_path).write_text("VALUE = 2\n")
    _git(work, "add", shared_path)
    # Commit 10s in the future so checkout_time is strictly after seeded duration stamp.
    future = (datetime.now(UTC) + timedelta(seconds=10)).isoformat()
    subprocess.run(
        ["git", "commit", "-q", "-m", "touch shared"],
        cwd=work,
        check=True,
        env={
            **_GIT_ENV,
            "GIT_COMMITTER_DATE": future,
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        },
    )
    sha2 = _git(work, "rev-parse", "HEAD")

    pr_run = RunContext(
        "github",
        "701",
        "pull_request",
        "refs/pull/42/merge",
        head_sha=sha2,
        base_ref="main",
        head_ref="feat/touch-shared",
        attempt="1",
        pull_request=42,
    )
    gh_output = tmp_path / "github_output.txt"
    matrix, planned = _legs.plan_legs(
        work, trigger="gate", run=pr_run, output=gh_output, store=store
    )

    assert planned == {
        "check-ubuntu-latest-3.14": 1,
        "check-macos-latest-3.14": 1,
        "check-windows-latest-3.14": 1,
    }
    assert matrix == {
        "include": [
            {"os": "ubuntu-latest", "python": "3.14"},
            {"os": "macos-latest", "python": "3.14"},
            {"os": "windows-latest", "python": "3.14"},
        ]
    }
    written = gh_output.read_text("utf-8").strip().splitlines()
    assert written == [
        f"matrix={json.dumps(matrix, separators=(',', ':'))}",
        "skip_check=false",
        "skip_docs=false",
    ]
    assert _shard.read_shard_plan(work, "701", store=store) == (planned, "")

    # Simulate the 3 unsharded check legs writing their leg artifact bundles.
    for os_label, leg, _runner_os, _dists in platforms:
        display = f"check ({os_label}, 3.14)"
        _metrics.write_leg_bundle(
            work,
            leg,
            {
                _metrics.ROW_FILE: {
                    "job": display,
                    "total_ms": 12000.0,
                    "tasks": {"check/test.pytest": 8000.0},
                    "task_steps": {},
                    "waits_ms": {},
                    "packages": {"alpha": {"tests_ms": 5000.0, "tests": 5}},
                    "items": {
                        f"packages/alpha/tests/test_{i:02d}.py": 1.0
                        for i in range(1, 6)
                    },
                    "slowest": [],
                    "scope": {"scope": "affected", "packages": ["packages/alpha"]},
                }
            },
        )

    # Gate job's fold reads plan/701 and accepts 1 shard per platform without refusing.
    _fold.fold_run(work, pr_run, folders={})

    # Collect timing row with a stub forge reporting the 3 unsharded jobs.
    started = "2026-12-04T06:00:00Z"
    ended = "2026-12-04T06:00:30Z"
    forge_run = Run(
        id=701,
        workflow=".github/workflows/ci.yml",
        head_sha=sha2,
        event="pull_request",
        status="completed",
        conclusion="success",
        created_at=started,
        started_at=started,
    )
    forge_jobs = tuple(
        Job(
            id=idx,
            name=f"check ({os_label}, 3.14)",
            status="completed",
            conclusion="success",
            started_at=started,
            completed_at=ended,
            steps=(),
        )
        for idx, (os_label, _leg, _r, _d) in enumerate(platforms, start=1)
    )

    class _Checks:
        def runs(self, *, head_sha: str = "", event: str = "") -> tuple[Run, ...]:
            del head_sha, event
            return (forge_run,)

        def jobs(self, run_id: int) -> tuple[Job, ...]:
            del run_id
            return forge_jobs

    class _Repo:
        checks = _Checks()

    repo = cast("Repository", _Repo())
    _metrics.collect(work, repo, pr_run, sha=sha2, verdict="green", trigger="gate")

    # Read from fm ci.timings (metrics.render): one shard per platform, no 2of4/2of2.
    rendered = "\n".join(_metrics.render(work))
    for os_label, _leg, _r, _d in platforms:
        assert f"  check ({os_label}, 3.14)" in rendered
    assert "shard " not in rendered

    # drop_halves drops plan/701 alongside run/701/*.
    dropped = _metrics.drop_halves(
        work, repo, pr_run, sha=sha2, job="gate", writers=("check",)
    )
    assert any("plan/701" in line and "dropped" in line for line in dropped)
    assert _shard.read_shard_plan(work, "701", store=store) == (None, "")


def test_fold_uses_planned_shard_count_and_refuses_missing_planned_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When plan/702 sets windows to 2 shards (of 4), fold proves 2 and refuses 1."""
    work, store, sha1 = _make_workspace_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)

    run = RunContext(
        "github",
        "702",
        "pull_request",
        "refs/pull/43/merge",
        head_sha=sha1,
        base_ref="main",
        attempt="1",
    )
    assert (
        _shard.write_shard_plan(
            work,
            "702",
            {"check-windows-latest-3.14": 2, "check-macos-latest-3.14": 1},
            store=store,
        )
        == ""
    )
    assert _fold.expected_shards(work, run) == {
        "check-windows-latest-3.14": (
            "check-windows-latest-3.14-1of2",
            "check-windows-latest-3.14-2of2",
        )
    }

    now = datetime.now(UTC)
    items = ["packages/alpha/tests/test_01.py", "packages/alpha/tests/test_02.py"]
    digest = _shard.files_digest(items)
    # Only 1of2 wrote -> fold must refuse naming missing 2of2.
    marker1 = _shard.ShardMarker(
        shard=_shard.Shard(1, 2),
        digest=digest,
        items=(items[0],),
        rows=("r1.json",),
        before=now,
        suites=("packages/alpha",),
        attempt="1",
    )
    _metrics.write_leg_bundle(
        work,
        "check-windows-latest-3.14-1of2",
        {
            _metrics.ROW_FILE: {
                "job": "check (windows-latest, 3.14, 1of2)",
                "total_ms": 5000.0,
                "tasks": {},
                "task_steps": {},
                "waits_ms": {},
                "packages": {},
                "items": {items[0]: 2.0},
                "slowest": [],
                "scope": {
                    "scope": "affected",
                    "packages": ["packages/alpha"],
                    "leg": "check-windows-latest-3.14-1of2",
                },
                "shard": _shard.marker_fields(marker1),
            }
        },
    )
    with pytest.raises(footman.Failed, match=r"check-windows-latest-3\.14-2of2"):
        _fold.fold_run(work, run, folders={})

    # Add 2of2 -> fold succeeds cleanly even though workshop.toml says 4 shards.
    marker2 = _shard.ShardMarker(
        shard=_shard.Shard(2, 2),
        digest=digest,
        items=(items[1],),
        rows=("r1.json",),
        before=now,
        suites=("packages/alpha",),
        attempt="1",
    )
    _metrics.write_leg_bundle(
        work,
        "check-windows-latest-3.14-2of2",
        {
            _metrics.ROW_FILE: {
                "job": "check (windows-latest, 3.14, 2of2)",
                "total_ms": 5000.0,
                "tasks": {},
                "task_steps": {},
                "waits_ms": {},
                "packages": {},
                "items": {items[1]: 2.0},
                "slowest": [],
                "scope": {
                    "scope": "affected",
                    "packages": ["packages/alpha"],
                    "leg": "check-windows-latest-3.14-2of2",
                },
                "shard": _shard.marker_fields(marker2),
            }
        },
    )
    _fold.fold_run(work, run, folders={})
    folded_row, why = _metrics.read_leg_json(
        work / _metrics.RUN_LEGS / git.slug("check-windows-latest-3.14"),
        _metrics.ROW_FILE,
    )
    assert why == ""
    assert folded_row is not None
    assert len(folded_row["shard"]["shards"]) == 2


def test_plan_legs_fails_open_on_dispatch_cold_store_and_escaped_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """workflow_dispatch, cold proved store, and escaped packages keep max_shards."""
    work, store, sha1 = _make_workspace_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._legs.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)

    def _lister(suite: Package) -> tuple[str, ...]:
        base = suite.directory / "tests"
        if not base.is_dir():
            return ()
        return tuple(
            sorted(f"{suite.path}/tests/{p.name}" for p in base.glob("test_*.py"))
        )

    from livery.workshop._queries import TEST_ITEMS as _TEST_ITEMS

    monkeypatch.setattr(
        _legs,
        "answer",
        lambda _r, q: {"test.pytest": _lister} if q == _TEST_ITEMS else {},
    )

    # 1. Cold proved store -> fails open to max_shards (macos=2, windows=4).
    pr_run = RunContext(
        "github",
        "801",
        "pull_request",
        "refs/pull/1/merge",
        head_sha=sha1,
        base_ref="main",
    )
    _matrix, planned = _legs.plan_legs(work, run=pr_run, store=store, record=False)
    assert planned == {
        "check-ubuntu-latest-3.14": 1,
        "check-macos-latest-3.14": 2,
        "check-windows-latest-3.14": 4,
    }

    # 2. workflow_dispatch -> full gate -> max_shards.
    dispatch = RunContext(
        "github", "802", "workflow_dispatch", "refs/heads/main", head_sha=sha1
    )
    _matrix, planned = _legs.plan_legs(work, run=dispatch, store=store, record=False)
    assert planned["check-windows-latest-3.14"] == 4
    assert planned["check-macos-latest-3.14"] == 2

    # 3. Active escape on packages/alpha -> reverts to whole run (max_shards).
    contract_digest = _sha256_file(work / "packages" / "alpha" / "workshop.toml")
    item_path = "packages/alpha/tests/test_01.py"
    item_digest = _sha256_file(work / item_path)
    escape = _proved.Escape(
        unit=f"test.pytest@{item_path}",
        item=item_path,
        package="packages/alpha",
        changed_files=("packages/alpha/src/alpha/shared.py",),
        contract_digest=contract_digest,
        item_digest=item_digest,
        when=datetime.now(UTC).isoformat(),
    )
    assert _proved.record_escapes(work, [escape], store=store) == ""
    _matrix, planned = _legs.plan_legs(work, run=pr_run, store=store, record=False)
    assert planned["check-windows-latest-3.14"] == 4
    assert planned["check-macos-latest-3.14"] == 2


def test_plan_legs_pins_shard_scopes_and_shards_align_against_mid_run_proved_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`plan/<run_id>` pins each split leg's scope so shards never diverge mid-run."""
    from livery.workshop import _quality, _scope
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import StepRecord

    work, store, sha1 = _make_workspace_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._legs.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._quality.state_store", lambda _r: store)

    # 1. read_planned_scope edge cases: empty args, missing plan, missing scopes,
    #    invalid scope name, and valid round-trip keyed by platform leg.
    assert _shard.read_planned_scope(
        work, "", "check-macos-latest-3.14", store=store
    ) == (
        None,
        "",
    )
    assert _shard.read_planned_scope(
        work, "999", "check-macos-latest-3.14", store=store
    ) == (
        None,
        "",
    )
    assert (
        _shard.write_shard_plan(
            work, "901", {"check-macos-latest-3.14": 2}, store=store
        )
        == ""
    )
    assert _shard.read_planned_scope(
        work, "901", "check-macos-latest-3.14-2of2", store=store
    ) == (None, "")
    assert (
        _shard.write_shard_plan(
            work,
            "902",
            {"check-macos-latest-3.14": 2},
            store=store,
            scopes={"check-macos-latest-3.14": {"scope": "bogus", "packages": []}},
        )
        == ""
    )
    bad_scope, bad_why = _shard.read_planned_scope(
        work, "902", "check-macos-latest-3.14-2of2", store=store
    )
    assert bad_scope is None and "invalid planned scope" in bad_why

    # 2. plan_legs writes scopes onto plan/<run_id> for split legs (count > 1).
    def _lister(suite: Package) -> tuple[str, ...]:
        base = suite.directory / "tests"
        if not base.is_dir():
            return ()
        return tuple(
            sorted(f"{suite.path}/tests/{p.name}" for p in base.glob("test_*.py"))
        )

    from livery.workshop._queries import TEST_ITEMS as _TEST_ITEMS

    monkeypatch.setattr(
        _legs,
        "answer",
        lambda _r, q: {"test.pytest": _lister} if q == _TEST_ITEMS else {},
    )
    pr_run = RunContext(
        "github",
        "903",
        "pull_request",
        "refs/pull/9/merge",
        head_sha=sha1,
        base_ref="main",
    )
    _matrix, planned = _legs.plan_legs(work, run=pr_run, store=store, record=True)
    assert planned["check-macos-latest-3.14"] == 2
    assert planned["check-ubuntu-latest-3.14"] == 1
    mac_scope, mac_why = _shard.read_planned_scope(
        work, "903", "check-macos-latest-3.14-2of2", store=store
    )
    assert mac_why == "" and mac_scope is not None
    assert mac_scope.scope == _scope.FULL
    # Unsharded leg (count == 1) does not pin a scope.
    assert _shard.read_planned_scope(
        work, "903", "check-ubuntu-latest-3.14", store=store
    ) == (None, "")

    # 3. Mid-run drift regression: plan/903 pinned FULL; shard 2of2 starts later when
    #    proved/main would otherwise narrow to AFFECTED -> shard 2of2 aligns to FULL!
    rec = StepRecord(
        step="pytest",
        phase="test",
        run=lambda _ctx: None,
        scope="package",
    )
    ctx_stub = PhaseContext(
        root=work,
        packages=(),
        trigger="pull-request",
        shard=_shard.Shard(2, 2),
    )
    fake_decision = _proved.UnitDecision(
        proved=frozenset({_proved.unit_id("test.pytest", "packages/beta")}),
        running=((rec, "packages/alpha", "changed"),),
        copied=(),
        matched_branches=(),
    )
    shard_run = RunContext(
        "github",
        "903",
        "pull_request",
        "refs/pull/9/merge",
        head_sha=sha1,
        base_ref="main",
        leg="check-macos-latest-3.14-2of2",
        attempt="1",
    )
    walked: list[frozenset[str]] = []
    monkeypatch.setattr(_quality, "workspace_root", lambda: work)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: shard_run)
    monkeypatch.setattr(_quality, "_current_trigger", lambda: "pull-request")
    monkeypatch.setattr(
        _quality,
        "_candidate_units",
        lambda _ctx: [(rec, "packages/alpha"), (rec, "packages/beta")],
    )
    monkeypatch.setattr(
        _quality,
        "_proved_decision",
        lambda *_a, **_kw: (ctx_stub, fake_decision, _proved.current_platform()),
    )
    monkeypatch.setattr(
        _quality,
        "walk",
        lambda _ctx, **kw: walked.append(kw.get("skip_units", frozenset())),
    )

    _quality._run_check(
        full=False,
        fix=False,
        base="main",
        trigger="pull-request",
        shard=_shard.Shard(2, 2),
    )
    marker = _scope.leg_scope(work)
    assert marker.scope == _scope.FULL
    assert marker.packages == ()
    assert walked == [frozenset()]

    # 4. Reverse direction: plan/904 pins AFFECTED(["packages/alpha"]), shard 2of2
    #    sees no proved rows (decided=None) -> aligns to AFFECTED(["packages/alpha"]).
    assert (
        _shard.write_shard_plan(
            work,
            "904",
            {"check-macos-latest-3.14": 2},
            store=store,
            scopes={
                "check-macos-latest-3.14": {
                    "scope": _scope.AFFECTED,
                    "packages": ["packages/alpha"],
                }
            },
        )
        == ""
    )
    shard_run_2 = dataclasses.replace(shard_run, run_id="904")
    walked.clear()
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: shard_run_2)
    monkeypatch.setattr(_quality, "_context", lambda **_kw: ctx_stub)
    monkeypatch.setattr(_quality, "_proved_decision", lambda *_a, **_kw: None)
    _quality._run_check(
        full=False,
        fix=False,
        base="main",
        trigger="pull-request",
        shard=_shard.Shard(2, 2),
    )
    marker2 = _scope.leg_scope(work)
    assert marker2.scope == _scope.AFFECTED
    assert marker2.packages == ("packages/alpha",)
    assert walked == [frozenset({_proved.unit_id("test.pytest", "packages/beta")})]


def test_candidate_units_includes_unsharded_judges_on_non_first_shard(
    tmp_path: Path,
) -> None:
    """Every shard evaluates the whole leg's judge set so scopes agree in ci.fold."""
    from livery.workshop import _phases, _quality, _shard

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "root-only"\nextensions = []\n', encoding="utf-8"
    )
    ctx_first = _phases.PhaseContext(
        root=tmp_path,
        packages=(),
        shard=_shard.Shard(1, 2),
    )
    ctx_second = _phases.PhaseContext(
        root=tmp_path,
        packages=(),
        shard=_shard.Shard(2, 2),
    )
    first_units = [(r.name, t) for r, t in _quality._candidate_units(ctx_first)]
    second_units = [(r.name, t) for r, t in _quality._candidate_units(ctx_second)]
    assert first_units, "expected at least one root-level judge"
    assert second_units == first_units


def test_pin_and_align_root_and_workspace_test_units_against_mid_run_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ci.legs`, `_align_with_sibling`, and markers include root `.` and `tests`."""
    from livery.workshop import _quality, _scope, _steps
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import StepRecord

    work, store, sha1 = _make_workspace_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._legs.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._quality.state_store", lambda _r: store)

    pkg_alpha = Package(
        work / "packages" / "alpha", "packages/alpha", "alpha", depends=()
    )
    ws_tests = Package(work / "tests", "tests", "workspace-tests", depends=())
    rec_pytest = StepRecord(
        step="pytest",
        phase="test",
        run=lambda _ctx: None,
        scope="workspace",
        extensions=("python",),
    )
    rec_root = StepRecord(
        step="rootcheck",
        phase="test",
        run=lambda _ctx: None,
        scope="workspace",
    )
    step_map = {"test.pytest": rec_pytest, "test.rootcheck": rec_root}
    monkeypatch.setattr(_steps, "step_for", lambda name: step_map[name])
    monkeypatch.setattr(
        _legs,
        "lookup_proved_rows_for_decision",
        lambda *_a, **_kw: ({"seed": object()}, {}, ""),
    )

    items_by_step = {
        "test.pytest": {
            "packages/alpha": ("packages/alpha/tests/test_a.py",),
            "tests": ("tests/test_ws.py",),
        },
        "test.rootcheck": {
            ".": ("test_root.py",),
        },
    }
    all_items = ("packages/alpha/tests/test_a.py", "test_root.py", "tests/test_ws.py")
    pr_run = RunContext(
        "github",
        "905",
        "pull_request",
        "refs/pull/10/merge",
        head_sha=sha1,
        base_ref="main",
    )

    def _pin_for(proved: frozenset[str]) -> tuple[str, tuple[str, ...]]:
        monkeypatch.setattr(
            _legs,
            "decide_units",
            lambda *_a, **_kw: _proved.UnitDecision(
                proved=proved, running=(), copied=(), matched_branches=()
            ),
        )
        _sel, _note, scope_name, scope_pkgs, _fps = _legs._selected_items_for_leg(
            work,
            leg="check-macos-latest-3.14",
            os_label="macos-latest",
            version="3.14",
            suites=(pkg_alpha, ws_tests),
            items_by_step=items_by_step,
            all_items=all_items,
            escaped=frozenset(),
            run=pr_run,
            trigger="pull-request",
            store=store,
        )
        return scope_name, scope_pkgs

    uid_alpha = _proved.unit_id("test.pytest", "packages/alpha")
    uid_tests = _proved.unit_id("test.pytest", "tests")
    uid_root = _proved.unit_id("test.rootcheck", ".")

    # 1. _selected_items_for_leg pins `.` and `tests` across every combination.
    assert _pin_for(frozenset()) == (_scope.FULL, ())
    assert _pin_for(frozenset({uid_alpha, uid_tests})) == (_scope.AFFECTED, (".",))
    assert _pin_for(frozenset({uid_alpha, uid_root})) == (_scope.AFFECTED, ("tests",))
    assert _pin_for(frozenset({uid_root, uid_tests})) == (
        _scope.AFFECTED,
        ("packages/alpha",),
    )
    assert _pin_for(frozenset({uid_alpha, uid_tests, uid_root})) == (
        _scope.NOTHING,
        (),
    )

    # 2. _align_with_sibling aligns `.` and `tests` even when live proved_units drifts.
    candidates = [
        (rec_pytest, "packages/alpha"),
        (rec_pytest, "tests"),
        (rec_root, "."),
    ]
    monkeypatch.setattr(_quality, "_candidate_units", lambda _ctx: candidates)
    ctx_stub = PhaseContext(
        root=work,
        packages=(pkg_alpha,),
        trigger="pull-request",
        shard=_shard.Shard(2, 2),
    )

    # Plan pins AFFECTED((".",)); live proved_units thinks `.` is proved and alpha runs.
    skip_dot, gate_dot, sc_dot, pkgs_dot, _ = _quality._align_with_sibling(
        ctx_stub,
        frozenset({uid_root, uid_tests}),
        [(rec_pytest, "packages/alpha", "changed")],
        _scope.LegScope(_scope.AFFECTED, (".",), leg="check-macos-latest-3.14"),
        proving_branch="",
    )
    assert gate_dot is False
    assert sc_dot == _scope.AFFECTED and pkgs_dot == (".",)
    assert uid_root not in skip_dot
    assert uid_alpha in skip_dot and uid_tests in skip_dot

    # Older plan pins AFFECTED(("packages/alpha",)) without `.`; both shards agree
    # to skip `.` and `tests` even if live proved_units says `.` is unproved.
    skip_old, _, sc_old, pkgs_old, _ = _quality._align_with_sibling(
        ctx_stub,
        frozenset(),
        [(rec_root, ".", "changed")],
        _scope.LegScope(
            _scope.AFFECTED, ("packages/alpha",), leg="check-macos-latest-3.14"
        ),
        proving_branch="",
    )
    assert sc_old == _scope.AFFECTED and pkgs_old == ("packages/alpha",)
    assert uid_alpha not in skip_old
    assert uid_root in skip_old and uid_tests in skip_old

    # Plan pins FULL -> `.` and `tests` both run even if live proved_units proved them.
    skip_full, _, sc_full, pkgs_full, _ = _quality._align_with_sibling(
        ctx_stub,
        frozenset({uid_alpha, uid_tests, uid_root}),
        [],
        _scope.LegScope(_scope.FULL, (), leg="check-macos-latest-3.14"),
        proving_branch="",
    )
    assert sc_full == _scope.FULL and pkgs_full == ()
    assert skip_full == frozenset()

    # Plan pins NOTHING -> `.` and `tests` skip even when live proved_units missed.
    skip_none, _, sc_none, pkgs_none, _ = _quality._align_with_sibling(
        ctx_stub,
        frozenset(),
        [(rec_root, ".", "changed"), (rec_pytest, "tests", "changed")],
        _scope.LegScope(_scope.NOTHING, (), leg="check-macos-latest-3.14"),
        proving_branch="",
    )
    assert sc_none == _scope.NOTHING and pkgs_none == ()
    assert {uid_alpha, uid_tests, uid_root} <= skip_none

    # 3. Unanchored _run_check writes AFFECTED((".",)) when only `.` runs.
    unsharded_run = RunContext(
        "github",
        "906",
        "pull_request",
        "refs/pull/10/merge",
        head_sha=sha1,
        base_ref="main",
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    fake_root_only = _proved.UnitDecision(
        proved=frozenset({uid_alpha, uid_tests}),
        running=((rec_root, ".", "changed"),),
        copied=(),
        matched_branches=(),
    )
    walked: list[frozenset[str]] = []
    monkeypatch.setattr(_quality, "workspace_root", lambda: work)
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context", lambda: unsharded_run
    )
    monkeypatch.setattr(_quality, "_current_trigger", lambda: "pull-request")
    monkeypatch.setattr(
        _quality,
        "_proved_decision",
        lambda *_a, **_kw: (
            PhaseContext(root=work, packages=(pkg_alpha,), trigger="pull-request"),
            fake_root_only,
            _proved.current_platform(),
        ),
    )
    monkeypatch.setattr(
        _quality,
        "walk",
        lambda _ctx, **kw: walked.append(kw.get("skip_units", frozenset())),
    )
    _quality._run_check(
        full=False,
        fix=False,
        base="main",
        trigger="pull-request",
        shard=_shard.ONE,
    )
    marker = _scope.leg_scope(work)
    assert marker.scope == _scope.AFFECTED
    assert marker.packages == (".",)
    assert walked == [frozenset({uid_alpha, uid_tests})]
