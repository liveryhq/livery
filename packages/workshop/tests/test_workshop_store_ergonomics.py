"""Store ergonomics: metadata-only store.ls, ABOUT series, and idle cruft pruning.

Refusals and safety deferrals come first: active sibling PID leases, lock files,
in-progress merge/rebase across linked worktrees, fast-path skip under 512 MiB,
and dry-run reporting. Then end-to-end proofs against real git repositories for
quarantined zero-leftover store.ls, zero blob reads, ABOUT single-ref merging
with legacy fallback, and reflog-preserving cruft pruning.
"""

from __future__ import annotations

import os
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from livery import git
from livery.forge import Repository
from livery.workshop import (
    _ci_context,
    _metrics,
    _proved,
    _series,
    _store_tasks,
    _sweep,
    _traces,
)
from livery.workshop._ci_context import state_store
from workshop_seeds import Seeds, _seed_home, pushed, seed_copier  # noqa: F401
from workshop_spawns import counting_spawns


def _git(cwd: Path, *args: str, input_bytes: bytes | None = None) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        input=input_bytes,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8", "replace")


def _object_files(root: Path) -> set[Path]:
    common = Path(_git(root, "rev-parse", "--git-common-dir").strip())
    if not common.is_absolute():
        common = (root / common).resolve()
    objs = common / "objects"
    return {p.relative_to(objs) for p in objs.rglob("*") if p.is_file()}


@pytest.fixture
def work(seeds: Seeds) -> Path:
    """A clone of a bare origin, one commit on main, pushed."""
    return seeds("pushed", pushed) / "work"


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


def _enable_ci(monkeypatch: pytest.MonkeyPatch, run_id: str = "42") -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", run_id)


# --- 1. Metadata-only store.ls + --sizes + desk quarantine --------------------


def test_store_ls_counts_rows_without_fetching_keyed_packs_or_reading_blobs(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "origin.git"
    _git(origin, "config", "uploadpack.allowFilter", "true")

    # Seed from CI: a large keyed proved-parts ref, a mirrored series, and a local
    # series with blobs/ prefix entries that must not be counted as rows.
    _enable_ci(monkeypatch, "10")
    assert (
        _metrics.SERIES.put(
            state_store(work),
            {"00000000000000000010.json": {"run": "10", "jobs": {}}},
            message="seed metrics",
        )
        == ""
    )
    assert (
        _proved.PROVED_PARTS.series("pytest", "main", "ubuntu").put(
            state_store(work),
            {"big.json": {"payload": "Z" * 65536}},
            message="seed big proved-parts",
        )
        == ""
    )
    # Switch to a fresh desk clone that holds none of the remote store objects.
    for key in ("GITHUB_ACTIONS", "GITHUB_RUN_ID"):
        monkeypatch.delenv(key, raising=False)
    desk = tmp_path / "desk"
    _git(tmp_path, "clone", "-q", "--no-local", str(origin), str(desk))
    assert (
        _proved.LOCAL.put(
            state_store(desk),
            {"unit-a.json": {"unit": "a"}, "unit-b.json": {"unit": "b"}},
            blobs={"reads/abc123.json": '{"files": []}'},
            message="seed local proved",
        )
        == ""
    )

    # Mirror the normal sync series into desk so metrics is already local.
    assert (
        git.fetch_store(state_store(desk), series=_series.mirrored_series(desk)).why
        == ""
    )

    # Guard that Series.rows is NEVER called by ls_flow (0 blob reads!).
    def _forbid_rows(self: git.Series, *args: object, **kwargs: object) -> Any:
        raise AssertionError(f"ls_flow read full rows for {self.name}")

    monkeypatch.setattr(git.Series, "rows", _forbid_rows)

    objs_before = _object_files(desk)
    with counting_spawns() as spawns:
        lines = _store_tasks.ls_flow(desk)

    # Only 1 ls-remote, 0 fetches (mirrored metrics is local, keyed families use
    # ls-remote map alone, absent remote series need 0 fetches).
    assert spawns["git ls-remote"] == 1, spawns
    assert spawns["git fetch"] == 0, spawns
    # Zero new objects left in desk's .git/objects.
    assert _object_files(desk) == objs_before
    # Counts match exact row counts (proved-local excludes reads/ blob!).
    assert "  metrics: remote, mirrored by sync, window 1000; 1 row(s)" in lines
    assert "  proved-local: local, no window; 2 row(s)" in lines
    assert (
        "  proved-parts/<extension>/<base>/<leg>: remote, fetched on read,"
        " no window; 1 key(s)" in lines
    )


def test_store_ls_quarantines_unmirrored_remote_series_and_reports_sizes(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "origin.git"
    _git(origin, "config", "uploadpack.allowFilter", "true")

    _enable_ci(monkeypatch, "15")
    assert (
        _metrics.SERIES.put(
            state_store(work),
            {"00000000000000000015.json": {"run": "15", "pad": "m" * 16384}},
            message="seed metrics",
        )
        == ""
    )
    assert (
        _traces.record_about(
            work,
            "a" * 40,
            "15",
            event="workflow_dispatch",
            ref="refs/heads/main",
        )
        == ""
    )
    for key in ("GITHUB_ACTIONS", "GITHUB_RUN_ID"):
        monkeypatch.delenv(key, raising=False)

    desk = tmp_path / "desk"
    _git(tmp_path, "clone", "-q", "--no-local", str(origin), str(desk))
    assert (
        git.fetch_store(state_store(desk), series=_series.mirrored_series(desk)).why
        == ""
    )
    # Add an unreachable blob into desk's .git/objects so cruft > 0.
    _git(desk, "hash-object", "-w", "--stdin", input_bytes=os.urandom(128 * 1024))

    objs_before = _object_files(desk)
    lines = _store_tasks.ls_flow(desk, sizes=True)
    # Unmirrored ABOUT series was counted cleanly without polluting desk .git/objects!
    assert _object_files(desk) == objs_before
    assert any(
        line.startswith(
            "  about-commits: remote, fetched on read, window 500; 1 row(s)"
        )
        for line in lines
    ), lines
    # Locally held mirrored metrics includes its MiB size.
    metrics_line = next(line for line in lines if line.startswith("  metrics:"))
    assert "MiB" in metrics_line
    # Summary footer reports reachable state-store MiB and unreachable cruft MiB.
    footer = lines[-1]
    assert "reachable state store" in footer
    assert "unreachable .git/objects cruft" in footer
    assert "MiB" in footer


def test_store_show_quarantines_desk_fetches_leaving_zero_new_objects(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "origin.git"
    _enable_ci(monkeypatch, "20")
    assert (
        _metrics.SERIES.put(
            state_store(work),
            {"00000000000000000020.json": {"run": "20", "payload": "x" * 8192}},
            message="seed metrics",
        )
        == ""
    )
    for key in ("GITHUB_ACTIONS", "GITHUB_RUN_ID"):
        monkeypatch.delenv(key, raising=False)

    desk = tmp_path / "desk"
    _git(tmp_path, "clone", "-q", "--no-local", str(origin), str(desk))
    objs_before = _object_files(desk)

    shown = _store_tasks.show_flow(desk, "metrics")
    assert any("00000000000000000020.json" in line for line in shown)
    assert _object_files(desk) == objs_before


# --- 2. Consolidated ABOUT single windowed Series + legacy fallback -----------


def _empty_forge() -> Repository:
    class _Checks:
        def runs(self, *, head_sha: str = "", event: str = "") -> tuple[object, ...]:
            return ()

    class _Repo:
        checks = _Checks()

    return cast(Repository, cast(Any, _Repo()))


def test_about_is_single_windowed_series_merges_runs_and_falls_back_to_legacy(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(_traces.ABOUT, git.Series)
    assert _traces.ABOUT.window == 500
    assert _traces.ABOUT.namespace == git.TRACE_NAMESPACE
    assert not _series.mirrored(_traces.ABOUT)

    _enable_ci(monkeypatch, "100")
    commit_new = "1" * 40
    commit_legacy = "2" * 40
    commit_both = "3" * 40
    filed_under = "f" * 40

    # Seed legacy per-commit refs FIRST to prove zero git D/F conflict when
    # pushing the new ABOUT series beside existing legacy refs!
    assert (
        _traces.LEGACY_ABOUT.series(commit_legacy).put(
            state_store(work),
            {
                "77": {
                    "run": "77",
                    "event": "workflow_dispatch",
                    "ref": "refs/heads/main",
                }
            },
            message="legacy about",
        )
        == ""
    )
    assert (
        _traces.LEGACY_ABOUT.series(commit_both).put(
            state_store(work),
            {
                "88": {
                    "run": "88",
                    "event": "workflow_dispatch",
                    "ref": "refs/heads/main",
                }
            },
            message="legacy about both",
        )
        == ""
    )

    # Record two separate runs for the same commit -> merged cleanly into one row!
    monkeypatch.setattr(git, "head_sha", lambda _root: commit_new)
    run_a = _ci_context.RunContext(
        "github", "101", "workflow_dispatch", "refs/heads/main", filed_under
    )
    run_b = _ci_context.RunContext(
        "github", "102", "workflow_dispatch", "refs/heads/main", filed_under
    )
    assert "recorded as the run of" in _traces.about(work, run=run_a)
    assert "recorded as the run of" in _traces.about(work, run=run_b)

    # Also record a newer run for commit_both on the new Series.
    monkeypatch.setattr(git, "head_sha", lambda _root: commit_both)
    run_c = _ci_context.RunContext(
        "github", "103", "workflow_dispatch", "refs/heads/main", filed_under
    )
    assert "recorded as the run of" in _traces.about(work, run=run_c)

    # New ABOUT series holds one consolidated row per commit, chronologically named.
    all_rows = _traces.ABOUT.rows(state_store(work))
    assert not all_rows.failed
    names = sorted(r.name for r in all_rows.rows)
    assert names == [
        f"00000000000000000102-{commit_new}.json",
        f"00000000000000000103-{commit_both}.json",
    ]

    repo = _empty_forge()
    # Both merged runs for commit_new are returned.
    found_new, lines_new = _traces.runs_about(work, repo, commit_new)
    assert lines_new == []
    assert {c.run_id for c in found_new} == {"101", "102"}
    assert all(c.recorded for c in found_new)

    # Legacy-only commit still resolves via fallback.
    found_legacy, lines_legacy = _traces.runs_about(work, repo, commit_legacy)
    assert lines_legacy == []
    assert [c.run_id for c in found_legacy] == ["77"]

    # Commit present in both new Series and legacy ref merges both without duplicates.
    found_both, lines_both = _traces.runs_about(work, repo, commit_both)
    assert lines_both == []
    assert {c.run_id for c in found_both} == {"88", "103"}

    # Remote sweep_store keeps legacy refs under 90 days and prunes them past 90 days.
    (work / "workshop.toml").write_text("", encoding="utf-8")
    now = datetime.now(UTC)
    young = _sweep.sweep_store(work, dry_run=False, now=now)
    assert not any(
        "refs/workshop-trace/about/" in line and "dropped" in line for line in young
    )
    future = now + timedelta(days=91)
    aged = _sweep.sweep_store(work, dry_run=False, now=future)
    assert any(
        "refs/workshop-trace/about/" in line and "dropped" in line for line in aged
    )
    assert _traces.LEGACY_ABOUT.listed(state_store(work)) == []


# --- 3. Idle-only automatic cruft pruning in _sweep.py ------------------------


def _make_bloated_checkout(
    tmp_path: Path, *, old_cruft_kb: int = 256
) -> tuple[Path, str, str, str]:
    """Build a checkout with a reflog-only commit, fresh blob, and old cruft blob."""
    repo = tmp_path / "bloated"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "c1")

    # Commit that will only be reachable via HEAD reflog after reset.
    (repo / "README.md").write_text("reflog-kept\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "c2-reflog")
    reflog_sha = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "reset", "--hard", "HEAD~1")

    # Large incompressible unreachable blob backdated 48 hours (> 24h expiration).
    old_blob = _git(
        repo,
        "hash-object",
        "-w",
        "--stdin",
        input_bytes=os.urandom(old_cruft_kb * 1024),
    ).strip()
    old_path = repo / ".git" / "objects" / old_blob[:2] / old_blob[2:]
    past = time.time() - 48 * 3600
    os.utime(old_path, (past, past))

    # Fresh unreachable blob (< 24h) that must survive 24h cruft expiration.
    fresh_blob = _git(
        repo,
        "hash-object",
        "-w",
        "--stdin",
        input_bytes=b"fresh-unreachable-payload\n",
    ).strip()
    return repo, reflog_sha, old_blob, fresh_blob


def _lower_cruft_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_sweep, "CRUFT_MIN_OBJECTS_BYTES", 64 * 1024)
    monkeypatch.setattr(_sweep, "CRUFT_MIN_UNREACHABLE_BYTES", 64 * 1024)
    monkeypatch.setattr(_sweep, "CRUFT_REACHABLE_MULTIPLIER", 4)


def test_cruft_pruning_fast_path_skips_under_threshold_with_zero_rev_list(
    tmp_path: Path,
) -> None:
    repo, _, _, _ = _make_bloated_checkout(tmp_path, old_cruft_kb=16)
    with counting_spawns() as spawns:
        lines = _sweep.prune_unreachable_objects(
            repo, dry_run=False, cache_dir=tmp_path / "cache"
        )
    assert lines == []
    assert spawns["git rev-list"] == 0, spawns
    assert spawns["git repack"] == 0, spawns


def test_cruft_pruning_defers_silently_on_active_pid_locks_or_worktree_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, old_blob, _ = _make_bloated_checkout(tmp_path)
    _lower_cruft_thresholds(monkeypatch)
    cache = tmp_path / "cache"

    # 1. Live sibling fm PID lease defers silently.
    common = _sweep._common_git_dir(repo)
    assert common is not None
    lease_dir = cache / "git-active"
    lease_dir.mkdir(parents=True)
    live_lease = lease_dir / f"{_sweep._lease_prefix(common)}-987654"
    live_lease.write_text("987654", encoding="utf-8")
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    assert _sweep.prune_unreachable_objects(repo, dry_run=False, cache_dir=cache) == []
    assert git.call(repo, "cat-file", "-e", old_blob).code == 0
    live_lease.unlink()
    monkeypatch.undo()
    _lower_cruft_thresholds(monkeypatch)

    # 2. gc.pid and *.lock defer silently.
    for blocker in (common / "gc.pid", common / "index.lock"):
        blocker.write_text("busy\n", encoding="utf-8")
        assert (
            _sweep.prune_unreachable_objects(repo, dry_run=False, cache_dir=cache) == []
        )
        blocker.unlink()

    # 3. MERGE_HEAD / REBASE_HEAD / CHERRY_PICK_HEAD / rebase-merge / rebase-apply
    #    in a linked worktree defer silently.
    wt = tmp_path / "linked"
    git.worktree_add(repo, wt, "HEAD", detach=True)
    wt_gitdir = common / "worktrees" / wt.name
    assert wt_gitdir.is_dir()
    for state_name in (
        "MERGE_HEAD",
        "REBASE_HEAD",
        "CHERRY_PICK_HEAD",
        "rebase-merge",
        "rebase-apply",
    ):
        marker = wt_gitdir / state_name
        if state_name.startswith("rebase-"):
            marker.mkdir()
        else:
            marker.write_text("deadbeef\n", encoding="utf-8")
        assert (
            _sweep.prune_unreachable_objects(repo, dry_run=False, cache_dir=cache) == []
        )
        if marker.is_dir():
            marker.rmdir()
        else:
            marker.unlink()

    # 4. --dry-run reports reclaimable cruft without deleting anything.
    dry = _sweep.prune_unreachable_objects(repo, dry_run=True, cache_dir=cache)
    assert len(dry) == 1 and "would prune" in dry[0] and "MiB" in dry[0]
    assert git.call(repo, "cat-file", "-e", old_blob).code == 0


def test_cruft_pruning_reclaims_old_cruft_and_preserves_reflogs_and_fresh_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, reflog_sha, old_blob, fresh_blob = _make_bloated_checkout(tmp_path)
    _lower_cruft_thresholds(monkeypatch)
    cache = tmp_path / "cache"

    # Seed a dead stale PID lease to prove it is cleaned up rather than blocking.
    common = _sweep._common_git_dir(repo)
    assert common is not None
    lease_dir = cache / "git-active"
    lease_dir.mkdir(parents=True)
    stale_lease = lease_dir / f"{_sweep._lease_prefix(common)}-888888"
    stale_lease.write_text("888888", encoding="utf-8")

    def _dead(pid: int, sig: int) -> None:
        if pid == 888888:
            raise ProcessLookupError("dead")
        raise ProcessLookupError("dead")

    monkeypatch.setattr(os, "kill", _dead)

    lines = _sweep.sweep_store(
        repo, dry_run=False, now=datetime.now(UTC), cache_dir=cache
    )
    assert not stale_lease.exists()
    assert any("pruned" in line and "unreachable cruft" in line for line in lines), (
        lines
    )

    # Old (> 24h) unreachable cruft blob is gone!
    assert git.call(repo, "cat-file", "-e", old_blob).code != 0
    # Fresh (< 24h) unreachable blob is preserved!
    assert git.call(repo, "cat-file", "-e", fresh_blob).code == 0
    # Reflog-only commit and HEAD reflog entries are 100% preserved!
    assert git.call(repo, "cat-file", "-e", reflog_sha).code == 0
    reflog = _git(repo, "reflog", "show", "HEAD")
    assert "c2-reflog" in reflog
