"""Tests for proved-parts bounds, orphan blobs, metrics compaction, and flaky reuse.

Refusals, edge cases, and CI safety invariants come first.
"""

from __future__ import annotations

import json
import subprocess
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.workshop import _metrics, _proved
from livery.workshop._ci_context import RunContext
from livery.workshop._packages import discover_packages
from livery.workshop._phases import PhaseContext
from livery.workshop._steps import PACKAGE, StepRecord

_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _clean_ci_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GITHUB_ACTIONS",
        "GITEA_ACTIONS",
        "GITLAB_CI",
        "GITHUB_EVENT_PATH",
        "GITHUB_SHA",
        "GITHUB_REF",
        "GITHUB_JOB",
        "GITHUB_RUN_ID",
        "WORKSHOP_SNAPSHOT",
    ):
        monkeypatch.delenv(name, raising=False)


def _init_repo_with_remote(tmp_path: Path) -> tuple[Path, git.StateStore]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(bare), str(work))
    _git(work, "config", "commit.gpgsign", "false")
    (work / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    (work / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    pkg = work / "packages" / "alpha"
    (pkg / "src" / "alpha").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (pkg / "src" / "alpha" / "mod.py").write_text("x = 1\n")
    (pkg / "tests" / "test_alpha.py").write_text("def test_ok(): assert True\n")
    (pkg / "pyproject.toml").write_text('[project]\nname = "demo-alpha"\n')
    (pkg / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-alpha"\n'
        '[categories]\nsource = ["src/**"]\ntest = ["tests/**"]\n'
    )
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "seed")
    _git(work, "push", "-qu", "origin", "main")
    store = git.StateStore(
        work,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="TEST_BOUNDS_SNAPSHOT",
    )
    return work, store


def _desk_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="TEST_BOUNDS_SNAPSHOT",
    )


def _cov_row(closure: str, fact_digests: tuple[str, ...]) -> str:
    return json.dumps(
        {
            "unit": "packages/alpha",
            "closure": closure,
            "parts": [
                {
                    "format": 3,
                    "files": {
                        f"packages/alpha/src/alpha/f{idx}.py": {"facts": digest}
                        for idx, digest in enumerate(fact_digests)
                    },
                }
            ],
        },
        sort_keys=True,
    )


def _oversized_metrics_row(run_id: str) -> dict[str, Any]:
    verbose_steps: dict[str, float] = {
        "check/test.pytest": 12_000.0,
        "check/lint.ruff": 1_200.0,
    }
    for i in range(220):
        verbose_steps[
            f"check/pytest -q packages/pkg-{i:03d}/tests/test_very_long_item_{i}.py "
            + ("x" * 100)
        ] = 50.0
    return {
        "schema": _metrics.SCHEMA,
        "when": "2026-12-01T10:05:00+00:00",
        "forge": "github",
        "run": run_id,
        "attempt": 1,
        "trigger": "gate",
        "entry": 0,
        "base": "main",
        "verdict": "green",
        "workflow": "ci.yml",
        "event": "push",
        "sha": "a" * 40,
        "checkout": "a" * 40,
        "ref": "refs/heads/main",
        "created_at": "2026-12-01T10:00:00Z",
        "started_at": "2026-12-01T10:00:05Z",
        "collected_at": "2026-12-01T10:05:00Z",
        "run_wall_ms": 295_000.0,
        "jobs": {
            "check (ubuntu-latest, 3.14)": {
                "total_ms": 40_000.0,
                "unsplit_ms": 5_000.0,
                "tasks": {
                    "check": 40_000.0,
                    **{f"check/sub-{i:03d}": float(i) for i in range(60)},
                },
                "task_steps": verbose_steps,
                "waits_ms": {"serial": 10.0},
                "packages": {"alpha": {"tests_ms": 12_000.0, "tests": 3}},
                "items": {f"packages/alpha/tests/t_{i}.py": 1.0 for i in range(50)},
                "slowest": [
                    {"test": f"packages/alpha/tests/t.py::t_{i}", "s": 2.0 - i * 0.05}
                    for i in range(30)
                ],
                "scope": {
                    "scope": "full",
                    "leg": "check-ubuntu-latest-3.14",
                    "packages": [f"packages/pkg-{i:02d}" for i in range(40)],
                },
                "conclusion": "success",
                "complete": True,
                "queued_ms": 5_000.0,
                "wall_ms": 45_000.0,
                "steps": [{"name": "Check", "ms": 40_000.0}],
            },
            "check (ubuntu-latest, 3.14, 1of2)": {
                "conclusion": "success",
                "status": "completed",
                "complete": True,
                "queued_ms": 5_000.0,
                "wall_ms": 45_000.0,
                "steps": [{"name": "Check", "ms": 40_000.0}],
            },
        },
    }


def _compact_metrics_row(run_id: str) -> dict[str, Any]:
    return {
        "schema": _metrics.SCHEMA,
        "when": "2026-12-02T10:05:00+00:00",
        "forge": "github",
        "run": run_id,
        "attempt": 1,
        "trigger": "gate",
        "entry": 0,
        "base": "main",
        "verdict": "green",
        "workflow": "ci.yml",
        "event": "push",
        "sha": "b" * 40,
        "checkout": "b" * 40,
        "ref": "refs/heads/main",
        "created_at": "2026-12-02T10:00:00Z",
        "started_at": "2026-12-02T10:00:05Z",
        "collected_at": "2026-12-02T10:05:00Z",
        "run_wall_ms": 30_000.0,
        "jobs": {
            "check (ubuntu-latest, 3.14)": {
                "total_ms": 20_000.0,
                "tasks": {"check": 20_000.0},
                "task_steps": {"check/test.pytest": 15_000.0},
                "waits_ms": {},
                "packages": {"alpha": {"tests_ms": 15_000.0, "tests": 2}},
                "slowest": [],
                "scope": {"scope": "full", "packages": []},
                "conclusion": "success",
                "complete": True,
                "queued_ms": 1_000.0,
                "wall_ms": 25_000.0,
                "steps": [],
            }
        },
    }


# --- 1. Proved-parts kept-row bounds and orphan blobs pruning -----------------


def test_merge_parts_entries_enforces_kept_cap_floor_and_orphan_blobs() -> None:
    """Promotion merge keeps <2h rows, caps aged closures at 5, drops orphan blobs."""
    assert _proved.KEEP_PARTS_CLOSURES == 5
    assert _proved.PARTS_MIN_KEPT_AGE.total_seconds() == 2 * 3600
    assert _proved.PARTS_KEPT_FOR.total_seconds() == 24 * 3600

    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")

    texts: dict[bytes, str] = {}

    def _oid(label: str, content: str) -> bytes:
        oid = label.encode("utf-8")
        texts[oid] = content
        return oid

    def _read_text(oid: bytes) -> str:
        return texts[oid]

    def _ts(delta: timedelta) -> str:
        return (now - delta).strftime("%Y%m%dT%H%M%SZ")

    # Main currently holds:
    # - current row at c_old (fact_old) -> will be replaced and demoted to <2h kept row
    # - 1 young kept row (<2h) at c_y1 (fact_y1)
    # - 5 aged kept rows (2h..24h): c_a1..c_a5 with facts fact_a1..fact_a5
    #   Plus a duplicate older stamp of c_y1 at 3h (fact_dup)
    #   With 2 distinct <2h closures (c_old demoted + c_y1), aged budget is 5 - 2 = 3:
    #   c_a1 (3h), c_a2 (4h), c_a3 (5h) survive; c_a4, c_a5, and dup_y1 drop.
    # - 1 expired kept row (26h) at c_exp (fact_exp) -> drops
    # - 1 already-orphaned blob (fact_dead) -> drops
    existing: dict[str, bytes] = {
        "packages-alpha.json": _oid("cur_old", _cov_row("c_old", ("fact_old",))),
        f"{_ts(timedelta(minutes=30))}.c_y1.packages-alpha.json": _oid(
            "ky1", _cov_row("c_y1", ("fact_y1",))
        ),
        f"{_ts(timedelta(hours=3))}.c_y1.packages-alpha.json": _oid(
            "kdup", _cov_row("c_y1", ("fact_dup",))
        ),
        f"{_ts(timedelta(hours=3, minutes=10))}.c_a1.packages-alpha.json": _oid(
            "ka1", _cov_row("c_a1", ("fact_a1",))
        ),
        f"{_ts(timedelta(hours=4))}.c_a2.packages-alpha.json": _oid(
            "ka2", _cov_row("c_a2", ("fact_a2",))
        ),
        f"{_ts(timedelta(hours=5))}.c_a3.packages-alpha.json": _oid(
            "ka3", _cov_row("c_a3", ("fact_a3",))
        ),
        f"{_ts(timedelta(hours=6))}.c_a4.packages-alpha.json": _oid(
            "ka4", _cov_row("c_a4", ("fact_a4",))
        ),
        f"{_ts(timedelta(hours=7))}.c_a5.packages-alpha.json": _oid(
            "ka5", _cov_row("c_a5", ("fact_a5",))
        ),
        f"{_ts(timedelta(hours=26))}.c_exp.packages-alpha.json": _oid(
            "kexp", _cov_row("c_exp", ("fact_exp",))
        ),
        "blobs/facts/fact_old.json": b"blob-old",
        "blobs/facts/fact_y1.json": b"blob-y1",
        "blobs/facts/fact_dup.json": b"blob-dup",
        "blobs/facts/fact_a1.json": b"blob-a1",
        "blobs/facts/fact_a2.json": b"blob-a2",
        "blobs/facts/fact_a3.json": b"blob-a3",
        "blobs/facts/fact_a4.json": b"blob-a4",
        "blobs/facts/fact_a5.json": b"blob-a5",
        "blobs/facts/fact_exp.json": b"blob-exp",
        "blobs/facts/fact_dead.json": b"blob-dead",
    }
    incoming: dict[str, bytes] = {
        "packages-alpha.json": _oid("cur_new", _cov_row("c_new", ("fact_new",))),
        "blobs/facts/fact_new.json": b"blob-new",
    }

    kept_oids, new_texts = _proved._merge_parts_entries_for_promotion(
        existing, incoming, _read_text, stamp=stamp, now=now
    )
    assert new_texts == {}

    # Current row updated; demoted current + 1 young + 3 newest aged = 5 kept.
    assert kept_oids["packages-alpha.json"] == b"cur_new"
    assert f"{stamp}.c_old.packages-alpha.json" in kept_oids
    kept_rows = [
        name
        for name in kept_oids
        if not name.startswith("blobs/") and name.count(".") > 1
    ]
    assert len(kept_rows) == 5
    kept_closures = {name.split(".")[1] for name in kept_rows}
    assert kept_closures == {"c_old", "c_y1", "c_a1", "c_a2", "c_a3"}

    # Live blobs for surviving current + kept rows stay 100% intact; orphaned blobs go.
    surviving_blobs = {name for name in kept_oids if name.startswith("blobs/")}
    assert surviving_blobs == {
        "blobs/facts/fact_new.json",
        "blobs/facts/fact_old.json",
        "blobs/facts/fact_y1.json",
        "blobs/facts/fact_a1.json",
        "blobs/facts/fact_a2.json",
        "blobs/facts/fact_a3.json",
    }


def test_sweep_proved_store_caps_kept_parts_and_prunes_orphan_part_blobs(
    tmp_path: Path,
) -> None:
    """sweep_proved_store enforces kept cap, 2h floor, and drops orphan part blobs."""
    work, store = _init_repo_with_remote(tmp_path)
    leg = "check-ubuntu-latest-3.14"
    parts_ref = _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg).ref
    now = datetime(2026, 12, 15, 14, 0, 0, tzinfo=UTC)

    def _ts(delta: timedelta) -> str:
        return (now - delta).strftime("%Y%m%dT%H%M%SZ")

    # Seed current row + 6 young (<2h) rows for unit A (all 6 must stay!) +
    # 2 aged rows for unit A (must drop since K=6 >= 5) +
    # 7 aged rows for unit B (newest 5 stay, oldest 2 drop) +
    # live & orphaned blobs/facts/*.json!
    seed_files: dict[str, str] = {
        "packages-alpha.json": _cov_row("cur_a", ("live_cur_a",)),
        "packages-beta.json": _cov_row("cur_b", ("live_cur_b",)),
        "blobs/facts/live_cur_a.json": '{"a":0}',
        "blobs/facts/live_cur_b.json": '{"b":0}',
        "blobs/facts/orphan_never_referenced.json": '{"dead":1}',
    }
    for i in range(1, 7):
        seed_files[f"{_ts(timedelta(minutes=15 * i))}.ya{i}.packages-alpha.json"] = (
            _cov_row(f"ya{i}", (f"fact_ya{i}",))
        )
        seed_files[f"blobs/facts/fact_ya{i}.json"] = f'{{"ya":{i}}}'
    for i in range(1, 3):
        seed_files[f"{_ts(timedelta(hours=2 + i))}.aa{i}.packages-alpha.json"] = (
            _cov_row(f"aa{i}", (f"fact_aa{i}",))
        )
        seed_files[f"blobs/facts/fact_aa{i}.json"] = f'{{"aa":{i}}}'
    for i in range(1, 8):
        seed_files[f"{_ts(timedelta(hours=2 + i))}.ab{i}.packages-beta.json"] = (
            _cov_row(f"ab{i}", (f"fact_ab{i}",))
        )
        seed_files[f"blobs/facts/fact_ab{i}.json"] = f'{{"ab":{i}}}'

    assert git.put(store, parts_ref, seed_files, message="seed bounded parts") == ""

    # Dry run reports drops without modifying ref.
    dry = _proved.sweep_proved_store(
        work, remote=True, dry_run=True, now=now, store=store
    )
    assert any("would drop 4 expired kept part(s)" in ln for ln in dry)
    assert any("would drop 5 unreferenced part blob(s)" in ln for ln in dry)
    before = git.read(store, parts_ref)
    assert before.files is not None and len(before.files) == len(seed_files)

    # Live sweep drops the 4 excess kept rows and 5 orphaned blobs in one commit.
    lines = _proved.sweep_proved_store(
        work, remote=True, dry_run=False, now=now, store=store
    )
    assert any("dropped 4 expired kept part(s)" in ln for ln in lines)
    assert any("dropped 5 unreferenced part blob(s)" in ln for ln in lines)

    after = git.read(store, parts_ref)
    assert after.files is not None
    # All 6 young (<2h) rows for alpha stay; both aged rows for alpha gone.
    alpha_kept = [n for n in after.files if n.endswith(".packages-alpha.json")]
    assert len(alpha_kept) == 6
    assert {n.split(".")[1] for n in alpha_kept} == {f"ya{i}" for i in range(1, 7)}
    # Newest 5 aged rows for beta (ab1..ab5) stay; ab6 & ab7 gone.
    beta_kept = [n for n in after.files if n.endswith(".packages-beta.json")]
    assert len(beta_kept) == 5
    assert {n.split(".")[1] for n in beta_kept} == {f"ab{i}" for i in range(1, 6)}
    # Orphan blobs (orphan_never_referenced, fact_aa1..2, fact_ab6..7) are gone;
    # every live blob for surviving current and kept rows stays intact.
    blobs_after = {n for n in after.files if n.startswith("blobs/")}
    expected_blobs = (
        {"blobs/facts/live_cur_a.json", "blobs/facts/live_cur_b.json"}
        | {f"blobs/facts/fact_ya{i}.json" for i in range(1, 7)}
        | {f"blobs/facts/fact_ab{i}.json" for i in range(1, 6)}
    )
    assert blobs_after == expected_blobs

    # Idempotent second sweep.
    assert (
        _proved.sweep_proved_store(
            work, remote=True, dry_run=False, now=now, store=store
        )
        == []
    )


# --- 2. Legacy metrics compaction helper -------------------------------------


def test_compact_legacy_metrics_refuses_outside_ci_and_handles_empty_store(
    tmp_path: Path,
) -> None:
    """Empty metrics ref returns []; live compaction refuses outside CI."""
    work, store = _init_repo_with_remote(tmp_path)
    assert _metrics.compact_legacy_metrics(work, dry_run=True, store=store) == []
    assert _metrics.compact_legacy_metrics(work, dry_run=False, store=store) == []

    # Plant an oversized row, then attempt non-dry-run compaction with a desk store.
    big = _oversized_metrics_row("3001")
    big_text = json.dumps(big, sort_keys=True)
    assert len(big_text.encode("utf-8")) > 16_384
    assert (
        git.put(
            store,
            _metrics.SERIES.ref,
            {_metrics.run_file("3001"): big_text},
            message="seed oversized",
        )
        == ""
    )
    desk = _desk_store(work)
    refused = _metrics.compact_legacy_metrics(work, dry_run=False, store=desk)
    assert refused and "only a CI run writes" in refused[0]


def test_compact_legacy_metrics_rewrites_oversized_only_and_preserves_compact_oids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """compact_legacy_metrics skips <=16KiB rows (0 parses, same OID) and slims big."""
    work, store = _init_repo_with_remote(tmp_path)
    big_name = _metrics.run_file("4001")
    small_name = _metrics.run_file("4002")
    big_text = json.dumps(_oversized_metrics_row("4001"), sort_keys=True)
    small_text = json.dumps(_compact_metrics_row("4002"), sort_keys=True)
    assert len(big_text.encode("utf-8")) > 16_384
    assert len(small_text.encode("utf-8")) <= 16_384

    assert (
        git.put(
            store,
            _metrics.SERIES.ref,
            {big_name: big_text, small_name: small_text},
            message="seed mixed metrics rows",
        )
        == ""
    )

    def _tree_oids() -> dict[str, str]:
        _git(work, "fetch", "-q", "origin", _metrics.SERIES.ref)
        out = _git(work, "ls-tree", "FETCH_HEAD")
        oids: dict[str, str] = {}
        for line in out.splitlines():
            meta, path = line.split("\t", 1)
            oids[path] = meta.split()[2]
        return oids

    oids_before = _tree_oids()

    # Spy on _metrics's json.loads: only the 1 oversized row should ever be parsed,
    # even when CI's ambient WORKSHOP_SNAPSHOT is populated in os.environ.
    ambient_snap = tmp_path / "ambient_ci_snapshot.json"
    ambient_snap.write_text(
        json.dumps({"root": "/ci/runner/checkout", "refs": {}, "local": []}),
        encoding="utf-8",
    )
    monkeypatch.setenv("WORKSHOP_SNAPSHOT", str(ambient_snap))
    parsed_count = 0
    real_loads = json.loads

    def _counting_loads(s: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal parsed_count
        parsed_count += 1
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(
        _metrics,
        "json",
        types.SimpleNamespace(loads=_counting_loads, dumps=json.dumps),
    )

    dry = _metrics.compact_legacy_metrics(work, dry_run=True, store=store)
    assert dry == [f"  {_metrics.SERIES.ref}: would compact 1 oversized row(s)"]
    assert parsed_count == 1
    assert _tree_oids() == oids_before

    parsed_count = 0
    lines = _metrics.compact_legacy_metrics(work, dry_run=False, store=store)
    assert lines == [f"  {_metrics.SERIES.ref}: compacted 1 oversized row(s)"]
    assert parsed_count == 1

    oids_after = _tree_oids()
    # Compact row kept its EXACT git blob OID; oversized row was rewritten smaller.
    assert oids_after[small_name] == oids_before[small_name]
    assert oids_after[big_name] != oids_before[big_name]

    after_files = git.read(store, _metrics.SERIES.ref).files
    assert after_files is not None
    assert len(after_files[big_name].encode("utf-8")) < len(big_text.encode("utf-8"))
    assert len(after_files[big_name].encode("utf-8")) < 8_000
    compacted_row = real_loads(after_files[big_name])
    assert compacted_row["schema"] == _metrics.SCHEMA
    assert compacted_row["jobs"]["check (ubuntu-latest, 3.14)"]["task_steps"] == {
        "check/lint.ruff": 1_200.0,
        "check/test.pytest": 12_000.0,
    }
    assert "items" not in compacted_row["jobs"]["check (ubuntu-latest, 3.14)"]
    assert "tasks" not in compacted_row["jobs"]["check (ubuntu-latest, 3.14, 1of2)"]

    # Second run parses 0 rows and returns [].
    parsed_count = 0
    assert _metrics.compact_legacy_metrics(work, dry_run=False, store=store) == []
    assert parsed_count == 0

    # Oversized malformed JSON and oversized unshrinkable row keep their exact OIDs.
    bad_name = _metrics.run_file("4003")
    unshrinkable_name = _metrics.run_file("4004")
    bad_text = "{" + ("x" * 20_000)
    unshrinkable_text = json.dumps(
        {
            "schema": _metrics.SCHEMA,
            "run": "4004",
            "extra_blob": "y" * 20_000,
            "jobs": {},
        },
        sort_keys=True,
    )
    assert (
        git.put(
            store,
            _metrics.SERIES.ref,
            {bad_name: bad_text, unshrinkable_name: unshrinkable_text},
            message="seed uncompactable oversized rows",
        )
        == ""
    )
    oids_uncompactable = _tree_oids()
    assert _metrics.compact_legacy_metrics(work, dry_run=True, store=store) == []
    assert _metrics.compact_legacy_metrics(work, dry_run=False, store=store) == []
    assert _tree_oids() == oids_uncompactable


# --- 3. Local proved-local green reuse on historically flaky units ------------


def test_local_proved_green_reuses_historically_flaky_main_unit_but_ci_reruns(
    tmp_path: Path,
) -> None:
    """Desk proved-local green overrides main flaky; CI and local flaky still rerun."""
    work, ci_store = _init_repo_with_remote(tmp_path)
    desk_store = _desk_store(work)
    packages = discover_packages(work)
    ctx = PhaseContext(root=work, packages=packages)
    step = StepRecord("fake", "test", lambda c: None, scope=PACKAGE)
    fp = _proved.step_fingerprint(step, ctx, "packages/alpha")
    unit = _proved.unit_id(step.name, "packages/alpha")

    ci_plat = _proved.Platform(
        os="ubuntu-latest", image="ubuntu24:20261204.1", python="3.14.6"
    )
    desk_plat = _proved.Platform(os="linux", image="6.8.0", python="3.14.2")
    leg = "check-ubuntu-latest-3-14"

    # Seed main with a historically flaky unit (green=1, red=1) for fp.
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step=step.name,
                    target="packages/alpha",
                    verdict=_proved.RED,
                    fingerprint=fp,
                    platform=ci_plat,
                    run="9101",
                    sha="1" * 40,
                    branch="main",
                ),
                _proved.Observation(
                    step=step.name,
                    target="packages/alpha",
                    verdict=_proved.GREEN,
                    fingerprint=fp,
                    platform=ci_plat,
                    run="9102",
                    sha="1" * 40,
                    branch="main",
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=ci_store,
        )
        == ""
    )
    # Mirror main into the desk's fetched namespace so desk lookup sees proved/main/*.
    git.fetch_store(desk_store, series=(), prefixes=("proved/main/",))

    # 1. Before running locally, desk sees main's flaky row and MUST run the unit.
    primary0, branch0, why0 = _proved.lookup_proved_rows_for_decision(
        work, run=None, platform=desk_plat, store=desk_store
    )
    assert why0 == ""
    d0 = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows=primary0,
        branch_rows=branch0,
        platform=desk_plat,
        exact_image=False,
    )
    assert d0.proved == frozenset()
    assert d0.running == ((step, "packages/alpha", "flaky"),)

    # 2. Developer runs locally and unit passes cleanly -> written to proved-local.
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step=step.name,
                    target="packages/alpha",
                    verdict=_proved.GREEN,
                    fingerprint=fp,
                    platform=desk_plat,
                )
            ],
            local=True,
            store=desk_store,
        )
        == ""
    )

    # Now desk lookup + decide_units reuses proved-local green despite main's flaky.
    primary1, branch1, why1 = _proved.lookup_proved_rows_for_decision(
        work, run=None, platform=desk_plat, store=desk_store
    )
    assert why1 == ""
    d1 = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows=primary1,
        branch_rows=branch1,
        platform=desk_plat,
        exact_image=False,
    )
    assert d1.proved == frozenset({unit})
    assert d1.running == ()
    assert d1.copied == ()
    assert d1.matched_branches == ()

    # 3. Inside CI (exact_image=True, or remote branch_rows with exact_image=False),
    # flaky on main still forces a rerun.
    main_run = RunContext(
        "github", "9200", "push", "refs/heads/main", head_sha="2" * 40, leg=leg
    )
    ci_primary, ci_branch, ci_why = _proved.lookup_proved_rows_for_decision(
        work, run=main_run, platform=ci_plat, store=ci_store
    )
    assert ci_why == ""
    d_ci = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows=ci_primary,
        branch_rows=ci_branch,
        platform=ci_plat,
        exact_image=True,
    )
    assert d_ci.proved == frozenset()
    assert d_ci.running == ((step, "packages/alpha", "flaky"),)

    # Remote branch green + main flaky still reruns even with exact_image=False.
    remote_green = _proved.UnitRow(
        unit=unit,
        step=step.name,
        target="packages/alpha",
        platform=ci_plat,
        entries=(
            _proved.ReadSetEntry(
                fingerprint=fp,
                verdict=_proved.GREEN,
                counts={"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
                run="9201",
                branch="feat/x",
                when="2026-12-15T10:00:00+00:00",
                platform=ci_plat,
            ),
        ),
    )
    d_sharded_ci = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows=ci_primary,
        branch_rows={unit: [("feat-x", remote_green)]},
        platform=ci_plat,
        exact_image=False,
    )
    assert d_sharded_ci.proved == frozenset()
    assert d_sharded_ci.running == ((step, "packages/alpha", "flaky"),)

    # 4. If proved-local itself records red on the same fingerprint, it is locally
    # flaky and still reruns on the desk.
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step=step.name,
                    target="packages/alpha",
                    verdict=_proved.RED,
                    fingerprint=fp,
                    platform=desk_plat,
                )
            ],
            local=True,
            store=desk_store,
        )
        == ""
    )
    primary2, branch2, why2 = _proved.lookup_proved_rows_for_decision(
        work, run=None, platform=desk_plat, store=desk_store
    )
    assert why2 == ""
    d_local_flaky = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows=primary2,
        branch_rows=branch2,
        platform=desk_plat,
        exact_image=False,
    )
    assert d_local_flaky.proved == frozenset()
    assert d_local_flaky.running == ((step, "packages/alpha", "flaky"),)

    # 5. Clean green on main MUST NOT hide a local red failure on the same fingerprint.
    clean_main = _proved.UnitRow(
        unit=unit,
        step=step.name,
        target="packages/alpha",
        platform=ci_plat,
        entries=(
            _proved.ReadSetEntry(
                fingerprint=fp,
                verdict=_proved.GREEN,
                counts={"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
                run="9300",
                branch="main",
                when="2026-12-15T11:00:00+00:00",
                platform=ci_plat,
            ),
        ),
    )
    local_red = _proved.UnitRow(
        unit=unit,
        step=step.name,
        target="packages/alpha",
        platform=desk_plat,
        entries=(
            _proved.ReadSetEntry(
                fingerprint=fp,
                verdict=_proved.RED,
                counts={"green": 0, "red": 1, "skipped": 0, "unfinished": 0},
                when="2026-12-15T11:05:00+00:00",
                platform=desk_plat,
            ),
        ),
    )
    d_local_red = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows={unit: [clean_main]},
        branch_rows={unit: [(_proved.LOCAL.name, local_red)]},
        platform=desk_plat,
        exact_image=False,
    )
    assert d_local_red.proved == frozenset()
    assert d_local_red.running == ((step, "packages/alpha", "verdict is red"),)
