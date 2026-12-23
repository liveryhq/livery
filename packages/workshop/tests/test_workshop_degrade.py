"""Tests for time-bounded CI degraded mode (``fm ci.degrade`` and CI integration)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from livery import git
from livery.footman import Failed
from livery.forge import Job
from livery.forge.testing import FakeForge
from livery.workshop._ci_context import SNAPSHOT_VARIABLE, RunContext
from livery.workshop._ci_tasks import _stamp_green_tree, degrade_flow
from livery.workshop._degrade import (
    MAX_DEGRADE_HOURS,
    SKIP_RUNNERS_VAR,
    DegradedRunner,
    active_degraded_runners,
    format_degraded_runners,
    format_duration,
    is_degradable_run,
    parse_degraded_runners,
    parse_duration,
)
from livery.workshop._plan import (
    plan_ci,
    promote_main_from_proved_tree,
)
from livery.workshop._proved import (
    FAMILY as PROVED_FAMILY,
)
from livery.workshop._proved import (
    MAIN as PROVED_MAIN,
)
from livery.workshop._proved import (
    Observation,
    Platform,
    ProvedTree,
    base_proved,
    head_tree_id,
    read_proved_tree,
    read_unit_rows,
    write_observations,
)
from livery.workshop._shard import read_degraded_runners, read_shard_plan


def _git_workspace(
    tmp_path: Path,
    *,
    runners: list[str] | None = None,
    pr_runners: list[str] | None = None,
    shards: dict[str, int] | None = None,
    extensions: list[str] | None = None,
) -> tuple[Path, git.StateStore]:
    """Create a real git workspace with bare origin and state store."""
    bare = tmp_path / "origin.git"
    root = tmp_path / "ws"
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(bare)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "clone", str(bare), str(root)], check=True, capture_output=True
    )
    for args in (
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.com"),
        ("config", "commit.gpgsign", "false"),
        ("checkout", "-B", "main"),
    ):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    runner_list = runners or ["ubuntu-latest", "macos-latest", "windows-latest"]
    ext_list = extensions if extensions is not None else ["queue"]
    ci_lines = [
        f"runners = {json.dumps(runner_list)}",
        'python-versions = ["3.14"]',
        "affected-legs = false",
    ]
    if shards:
        pairs = ", ".join(f'"{k}" = {v}' for k, v in shards.items())
        ci_lines.append(f"shards = {{ {pairs} }}")
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        f"extensions = {json.dumps(ext_list)}\n\n"
        "[forge]\n"
        'kind = "github"\n'
        'owner = "acme"\n\n'
        "[ci]\n" + "\n".join(ci_lines) + "\n",
        encoding="utf-8",
    )
    app = root / "packages" / "app"
    (app / "tests").mkdir(parents=True, exist_ok=True)
    (app / "workshop.toml").write_text('name = "demo-app"\nextensions = []\n')
    (app / "tests" / "test_app.py").write_text("def test_ok() -> None:\n    pass\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: init"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    store = git.StateStore(
        root,
        in_ci=True,
        identity=git.tool_identity("fm"),
        snapshot_variable=SNAPSHOT_VARIABLE,
        prog="fm",
    )
    return root, store


# --- Pure parsing, duration, TTL expiry, and safety cap -------------------


def test_parse_duration_valid_and_refusals() -> None:
    assert parse_duration("30m") == timedelta(minutes=30)
    assert parse_duration("4h") == timedelta(hours=4)
    assert parse_duration("12H") == timedelta(hours=12)
    assert parse_duration("1d") == timedelta(days=1)
    assert parse_duration("24h") == timedelta(hours=MAX_DEGRADE_HOURS)

    for bad in ("", "   ", "0m", "0h", "-4h", "1.5h", "4w", "abc", "4"):
        with pytest.raises(ValueError):
            parse_duration(bad)

    for too_long in ("25h", "2d", "1441m"):
        with pytest.raises(ValueError, match="24h"):
            parse_duration(too_long)

    assert format_duration(timedelta(hours=3, minutes=45)) == "3h 45m"
    assert format_duration(timedelta(hours=4)) == "4h"
    assert format_duration(timedelta(minutes=25)) == "25m"
    assert format_duration(timedelta(seconds=30)) == "<1m"
    assert format_duration(timedelta(0)) == "0m"


def test_parse_and_format_degraded_runners_handles_expiry_and_malformed() -> None:
    now = datetime(2026, 12, 8, 22, 0, 0, tzinfo=UTC)
    warnings: list[str] = []
    raw = (
        "macos-latest@2026-12-09T02:00:00Z,"
        "expired-runner@2026-12-08T21:59:59Z,"
        "exact-boundary@2026-12-08T22:00:00Z,"
        "windows-latest@2026-12-09T00:30:00+00:00,"
        "bad-no-at,"
        "bad-time@not-a-date,"
        "naive-time@2026-12-09T02:00:00,"
        "macos-latest@2026-12-09T04:00:00Z,"
        " , "
    )
    entries = parse_degraded_runners(raw, now=now, warn=warnings.append)
    assert entries == (
        DegradedRunner("macos-latest", datetime(2026, 12, 9, 4, 0, 0, tzinfo=UTC)),
        DegradedRunner("windows-latest", datetime(2026, 12, 9, 0, 30, 0, tzinfo=UTC)),
    )
    # Expired entries are silently dropped; only malformed entries warn.
    assert len(warnings) == 3
    assert any("bad-no-at" in w for w in warnings)
    assert any("bad-time@not-a-date" in w for w in warnings)
    assert any("naive-time@2026-12-09T02:00:00" in w for w in warnings)

    formatted = format_degraded_runners(entries)
    assert (
        formatted
        == "macos-latest@2026-12-09T04:00:00Z,windows-latest@2026-12-09T00:30:00Z"
    )
    assert parse_degraded_runners(formatted, now=now) == entries


def test_active_degraded_runners_filters_unknown_and_never_skips_all(
    tmp_path: Path,
) -> None:
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n',
        encoding="utf-8",
    )
    now = datetime(2026, 12, 8, 22, 0, 0, tzinfo=UTC)
    future = "2026-12-09T02:00:00Z"

    # Unknown runner ignored; known runner kept.
    active = active_degraded_runners(
        tmp_path,
        environ={SKIP_RUNNERS_VAR: f"macos-latest@{future},bogus-os@{future}"},
        now=now,
    )
    assert [e.runner for e in active] == ["macos-latest"]

    # Marking ALL configured runners degraded protects runners[0] (ubuntu-latest).
    warnings: list[str] = []
    guarded = active_degraded_runners(
        tmp_path,
        environ={SKIP_RUNNERS_VAR: f"ubuntu-latest@{future},macos-latest@{future}"},
        now=now,
        warn=warnings.append,
    )
    assert [e.runner for e in guarded] == ["macos-latest"]
    assert any(
        "refusing to skip all runners" in w and "ubuntu-latest" in w for w in warnings
    )


# --- plan_ci integration ------------------------------------------------


def test_plan_ci_skips_degraded_runner_on_pr_and_ignores_on_dispatch_and_schedule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, store = _git_workspace(
        tmp_path,
        runners=["ubuntu-latest", "macos-latest", "windows-latest"],
        pr_runners=["ubuntu-latest", "macos-latest", "windows-latest"],
    )
    future = (datetime.now(UTC) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv(SKIP_RUNNERS_VAR, f"macos-latest@{future}")

    pr_run = RunContext(
        forge="github",
        run_id="42",
        event="pull_request",
        ref="refs/pull/7/merge",
        head_sha="a" * 40,
        base_ref="main",
        head_ref="feat/x",
    )
    matrix, planned = plan_ci(root, run=pr_run, store=store, record=True)
    out = capsys.readouterr().out
    assert "WARNING: degraded mode — skipping macos-latest until" in out
    assert f"({SKIP_RUNNERS_VAR})" in out
    assert [e["os"] for e in matrix["include"]] == ["ubuntu-latest", "windows-latest"]
    assert "test-macos-latest-3.14" not in planned
    assert set(planned) == {"test-ubuntu-latest-3.14", "test-windows-latest-3.14"}

    # plan/<run_id> records degraded_runners bound to head_tree_id(root).
    tree_id = head_tree_id(root)
    saved_counts, why = read_shard_plan(root, "42", store=store)
    assert not why and saved_counts == planned
    degraded_saved, d_why = read_degraded_runners(
        root, "42", expected_tree=tree_id, store=store
    )
    assert not d_why and degraded_saved == ("macos-latest",)
    wrong_tree, _ = read_degraded_runners(
        root, "42", expected_tree="0" * 40, store=store
    )
    assert wrong_tree == ()

    # workflow_dispatch and schedule runs ignore degraded mode.
    for event in ("workflow_dispatch", "schedule"):
        full_run = RunContext(
            forge="github",
            run_id="43",
            event=event,
            ref="refs/heads/main",
            head_sha="b" * 40,
            base_ref="",
        )
        full_matrix, full_planned = plan_ci(
            root, run=full_run, store=store, record=False
        )
        full_out = capsys.readouterr().out
        assert f"ignoring degraded mode on {event} run" in full_out
        assert [e["os"] for e in full_matrix["include"]] == [
            "ubuntu-latest",
            "macos-latest",
            "windows-latest",
        ]
        assert "test-macos-latest-3.14" in full_planned


def test_plan_ci_refuses_to_empty_pr_runners_when_all_degraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Test refusing to skip all runners on PR when only one runner exists.
    root, store = _git_workspace(
        tmp_path,
        runners=["ubuntu-latest"],
    )
    future = (datetime.now(UTC) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv(SKIP_RUNNERS_VAR, f"ubuntu-latest@{future}")
    pr_run = RunContext(
        forge="github",
        run_id="44",
        event="pull_request",
        ref="refs/pull/8/merge",
        head_sha="a" * 40,
        base_ref="main",
        head_ref="feat/y",
    )
    matrix, planned = plan_ci(root, run=pr_run, store=store, record=False)
    out = capsys.readouterr().out
    assert "refusing to skip all runners" in out
    assert [e["os"] for e in matrix["include"]] == ["ubuntu-latest"]
    assert list(planned) == ["test-ubuntu-latest-3.14"]


# --- ProvedTree.degraded, _stamp_green_tree, main narrowing & promotion ---


def test_proved_tree_degraded_roundtrip_and_main_narrowing_promotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Backwards compatibility: empty degraded omitted from dict; absent key reads ().
    plain = ProvedTree(
        tree="t" * 40,
        branch="feat-a",
        run="10",
        sha="s" * 40,
        legs=("test-ubuntu-latest-3.14",),
    )
    assert "degraded" not in plain.to_dict()
    assert ProvedTree.from_dict(plain.to_dict()) == plain

    degraded_tree = ProvedTree(
        tree="t" * 40,
        branch="feat-a",
        run="10",
        sha="s" * 40,
        legs=("test-macos-latest-3.14", "test-ubuntu-latest-3.14"),
        degraded=("macos-latest",),
    )
    dumped = degraded_tree.to_dict()
    assert dumped["degraded"] == ["macos-latest"]
    assert ProvedTree.from_dict(dumped) == degraded_tree

    # Full end-to-end: degraded PR stamps proved/trees, main verifies cleanly,
    # and promote_proved_tree_to_main promotes ONLY the non-degraded legs.
    root, store = _git_workspace(
        tmp_path,
        runners=["ubuntu-latest", "macos-latest"],
        pr_runners=["ubuntu-latest", "macos-latest"],
        extensions=["queue"],
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._plan.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)

    future = (datetime.now(UTC) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv(SKIP_RUNNERS_VAR, f"macos-latest@{future}")

    pr_run = RunContext(
        forge="github",
        run_id="99",
        event="pull_request",
        ref="refs/pull/12/merge",
        head_sha=git.head_sha(root),
        base_ref="main",
        head_ref="feat/degraded",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)

    # Seed main's existing macos proved row AND branch's ubuntu proved row.
    main_macos_obs = Observation(
        step="lint.ruff",
        target="packages/demo",
        verdict="green",
        fingerprint="fp-main-macos",
        platform=Platform(os="macos-latest", image="", python="3.14"),
        run="50",
        sha="1" * 40,
        branch="main",
    )
    branch_ubuntu_obs = Observation(
        step="lint.ruff",
        target="packages/demo",
        verdict="green",
        fingerprint="fp-branch-ubuntu",
        platform=Platform(os="ubuntu-latest", image="", python="3.14"),
        run="99",
        sha=git.head_sha(root),
        branch="feat/degraded",
    )
    assert (
        write_observations(
            root,
            [main_macos_obs],
            base=PROVED_MAIN,
            leg="test-macos-latest-3.14",
            store=store,
        )
        == ""
    )
    assert (
        write_observations(
            root,
            [branch_ubuntu_obs],
            base=git.slug("feat/degraded"),
            leg="test-ubuntu-latest-3.14",
            store=store,
        )
        == ""
    )

    # Plan legs records degraded runner, then gate stamps with only ubuntu job.
    plan_ci(root, run=pr_run, store=store, record=True)
    jobs = (
        Job(
            id=1,
            name="test (ubuntu-latest, 3.14)",
            status="completed",
            conclusion="success",
        ),
    )
    _stamp_green_tree(root, jobs)
    stamp_out = capsys.readouterr().out
    assert "degraded, skipped: macos-latest" in stamp_out

    tree_id = head_tree_id(root)
    stamped, why = read_proved_tree(root, tree_id, store=store)
    assert not why and stamped is not None
    assert stamped.degraded == ("macos-latest",)
    # Degraded runners' unrun legs are never fabricated into stamped.legs.
    assert stamped.legs == ("test-ubuntu-latest-3.14",)
    assert base_proved(root, "main", store=store) == (False, "")

    # Main push promotes ubuntu-latest, logs degraded note, and keeps macos-latest.
    monkeypatch.delenv(SKIP_RUNNERS_VAR, raising=False)
    main_run = RunContext(
        forge="github",
        run_id="100",
        event="push",
        ref="refs/heads/main",
        head_sha=git.head_sha(root),
        base_ref="",
    )
    assert promote_main_from_proved_tree(root, run=main_run, store=store) is True
    verify_out = capsys.readouterr().out
    assert "note: tree proved in degraded mode (skipped: macos-latest)" in verify_out
    assert "degraded, skipped: macos-latest" in verify_out

    ubuntu_rows, u_why = read_unit_rows(
        root, base=PROVED_MAIN, leg="test-ubuntu-latest-3.14", store=store
    )
    assert not u_why and len(ubuntu_rows) == 1
    assert ubuntu_rows[0].entries[0].fingerprint == "fp-branch-ubuntu"

    macos_rows, m_why = read_unit_rows(
        root, base=PROVED_MAIN, leg="test-macos-latest-3.14", store=store
    )
    assert not m_why and len(macos_rows) == 1
    assert macos_rows[0].entries[0].fingerprint == "fp-main-macos"
    assert PROVED_FAMILY.name == "proved"


# --- CLI verb fm ci.degrade -----------------------------------------------


def test_ci_degrade_cli_skip_status_clear_and_refusals(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n',
        encoding="utf-8",
    )
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    now = datetime(2026, 12, 8, 22, 0, 0, tzinfo=UTC)

    # Initial status: no runners degraded.
    degrade_flow(repo, tmp_path, status=True, now=now)
    assert "no runners degraded" in capsys.readouterr().out

    # Bare invocation (no flags) also shows status.
    degrade_flow(repo, tmp_path, now=now)
    assert "no runners degraded" in capsys.readouterr().out

    # Skip macos-latest for 4h.
    degrade_flow(repo, tmp_path, skip="macos-latest", duration="4h", now=now)
    out = capsys.readouterr().out
    assert "DEGRADED: skipping macos-latest until 2026-12-09T02:00:00Z" in out
    assert repo.variables.get(SKIP_RUNNERS_VAR) == "macos-latest@2026-12-09T02:00:00Z"

    # Merge a second runner (windows-latest for 2h) while keeping macos-latest.
    degrade_flow(repo, tmp_path, skip="windows-latest", duration="2h", now=now)
    capsys.readouterr()
    assert (
        repo.variables.get(SKIP_RUNNERS_VAR)
        == "macos-latest@2026-12-09T02:00:00Z,windows-latest@2026-12-09T00:00:00Z"
    )

    # Status --json reports both active entries and remaining seconds.
    degrade_flow(repo, tmp_path, status=True, as_json=True, now=now)
    payload = json.loads(capsys.readouterr().out)
    assert payload["variable"] == SKIP_RUNNERS_VAR
    assert [item["runner"] for item in payload["degraded"]] == [
        "macos-latest",
        "windows-latest",
    ]
    assert payload["degraded"][0]["remaining_seconds"] == 4 * 3600

    # Refusals: cannot degrade the last remaining runner (ubuntu-latest).
    with pytest.raises(Failed, match="at least one runner must remain active"):
        degrade_flow(repo, tmp_path, skip="ubuntu-latest", duration="1h", now=now)

    # Refusals: unknown runner, duration > 24h, conflicting flags.
    with pytest.raises(Failed, match="unknown runner"):
        degrade_flow(repo, tmp_path, skip="freebsd-latest", duration="1h", now=now)
    with pytest.raises(Failed, match="24h"):
        degrade_flow(repo, tmp_path, skip="macos-latest", duration="48h", now=now)
    with pytest.raises(Failed, match="not both"):
        degrade_flow(repo, tmp_path, skip="macos-latest", clear=True, now=now)
    with pytest.raises(Failed, match="not both"):
        degrade_flow(repo, tmp_path, clear=True, status=True, now=now)

    # Clear deletes the variable and reports clean status.
    degrade_flow(repo, tmp_path, clear=True, now=now)
    clear_out = capsys.readouterr().out
    assert f"cleared {SKIP_RUNNERS_VAR}" in clear_out
    assert repo.variables.get(SKIP_RUNNERS_VAR) is None

    degrade_flow(repo, tmp_path, status=True, now=now)
    assert "no runners degraded" in capsys.readouterr().out


def test_is_degradable_run_and_queue_batch_degrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert is_degradable_run("pull_request") is True
    assert is_degradable_run("push", "refs/heads/livery-queue/batch-abc123") is True
    assert is_degradable_run("push", "refs/heads/main") is False
    assert is_degradable_run("push", "") is False
    assert is_degradable_run("schedule", "refs/heads/main") is False
    assert is_degradable_run("workflow_dispatch", "refs/heads/main") is False

    root, store = _git_workspace(
        tmp_path,
        runners=["ubuntu-latest", "macos-latest", "windows-latest"],
        pr_runners=["ubuntu-latest", "macos-latest", "windows-latest"],
    )
    future = (datetime.now(UTC) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv(SKIP_RUNNERS_VAR, f"macos-latest@{future}")

    batch_run = RunContext(
        forge="github",
        run_id="99",
        event="push",
        ref="refs/heads/livery-queue/batch-deadbeef",
        head_sha="c" * 40,
        base_ref="main",
        head_ref="",
    )
    matrix, planned = plan_ci(root, run=batch_run, store=store, record=True)
    out = capsys.readouterr().out
    assert "WARNING: degraded mode — skipping macos-latest until" in out
    assert [e["os"] for e in matrix["include"]] == ["ubuntu-latest", "windows-latest"]
    assert "test-macos-latest-3.14" not in planned

    # Fallback fold platform discovery also honours degraded mode on queue batches.
    from livery.workshop._fold import expected_shards

    (root / "workshop.toml").write_text(
        (root / "workshop.toml").read_text(encoding="utf-8")
        + 'shards = { "ubuntu-latest" = 2, "macos-latest" = 2 }\n',
        encoding="utf-8",
    )
    batch_unplanned = RunContext(
        forge="github",
        run_id="",
        event="push",
        ref="refs/heads/livery-queue/batch-deadbeef",
        head_sha="c" * 40,
        base_ref="main",
        head_ref="",
    )
    platforms = expected_shards(root, batch_unplanned)
    assert "test-ubuntu-latest-3.14" in platforms
    assert "test-macos-latest-3.14" not in platforms
