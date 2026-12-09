"""Tests for coverage.union under 4-tier PR narrowing."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from livery import git
from livery.extensions.coverage import _union as coverage_union
from livery.workshop import (
    RunContext,
    discover_packages,
    head_tree_id,
    state_store,
)
from livery.workshop._shard import write_shard_plan


def _make_repo(tmp_path: Path) -> tuple[Path, git.StateStore]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    git.run(bare, "init", "--bare", "-b", "main")

    work = tmp_path / "work"
    work.mkdir()
    git.run(work, "init", "-b", "main")
    git.run(work, "config", "user.name", "Test User")
    git.run(work, "config", "user.email", "test@example.com")
    git.run(work, "config", "commit.gpgsign", "false")
    git.run(work, "remote", "add", "origin", str(bare))

    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n\n"
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'pull-request-runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    pkg = work / "packages" / "site"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "demo-site"\nextensions = []\n[ci]\nplatform-neutral = true\n',
        encoding="utf-8",
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


@pytest.mark.parametrize(
    ("tier", "skip_docs"),
    [("notes-only", True), ("docs-only", False)],
)
def test_combine_union_skips_cleanly_for_notes_and_docs_only_prs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tier: str,
    skip_docs: bool,
) -> None:
    """When plan/<run_id> skips check for HEAD's tree, combine_union returns ()."""
    work, store = _make_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)

    pr_run = RunContext(
        forge="github",
        run_id="901",
        event="pull_request",
        ref="refs/pull/5/merge",
        head_sha=git.head_sha(work),
        base_ref="main",
        head_ref=f"docs/{tier}",
        pull_request=5,
    )
    tree_id = head_tree_id(work)
    assert (
        write_shard_plan(
            work,
            "901",
            {},
            store=store,
            narrowed_tier=tier,
            narrowed_tree=tree_id,
            skip_check=True,
            skip_docs=skip_docs,
        )
        == ""
    )
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context", lambda _env=None: pr_run
    )
    assert coverage_union.combine_union(work, discover_packages(work)) == ()


def test_expected_legs_narrows_to_single_runner_for_platform_neutral_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Platform-neutral plan restricts due legs so macOS/Windows carry from main."""
    work, store = _make_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)

    pr_run = RunContext(
        forge="github",
        run_id="902",
        event="pull_request",
        ref="refs/pull/6/merge",
        head_sha=git.head_sha(work),
        base_ref="main",
        head_ref="feat/site",
        pull_request=6,
    )
    tree_id = head_tree_id(work)
    assert (
        write_shard_plan(
            work,
            "902",
            {"check-ubuntu-latest-3.14": 1},
            store=store,
            narrowed_tier="platform-neutral",
            narrowed_tree=tree_id,
        )
        == ""
    )

    every, due = coverage_union.expected_legs(work, pr_run)
    assert every == [
        "check-ubuntu-latest-3.14",
        "check-macos-latest-3.14",
        "check-windows-latest-3.14",
    ]
    assert due == ["check-ubuntu-latest-3.14"]

    # Stale tree mismatch falls open to all configured pull-request legs.
    assert (
        write_shard_plan(
            work,
            "903",
            {"check-ubuntu-latest-3.14": 1},
            store=store,
            narrowed_tier="platform-neutral",
            narrowed_tree="0" * 40,
        )
        == ""
    )
    stale_run = dataclasses.replace(pr_run, run_id="903")
    _every_stale, due_stale = coverage_union.expected_legs(work, stale_run)
    assert due_stale == every


def test_coverage_batch_branch_reuses_member_bases_and_batch_member_fast_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Queue batch pushes reuse member bases; batch-member main pushes fast-exit."""
    from livery.extensions.coverage import _leg as coverage_leg
    from livery.extensions.coverage import _record as coverage_record
    from livery.workshop import (
        BatchProvenance,
        stamp_batch_proved_trees,
        write_batch_provenance,
    )

    work, store = _make_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)

    # record_bases / record_prefixes support deduplicated extra_bases.
    assert coverage_record.record_bases(
        "livery-queue/batch-1",
        extra_bases=("feat/a", "feat/b", "feat/a", "main"),
    ) == ("livery-queue/batch-1", "feat/a", "feat/b", "main")
    prefixes = coverage_record.record_prefixes(
        "livery-queue/batch-1", extra_bases=("feat/a",)
    )
    assert any("feat-a" in p for p in prefixes)

    sha = git.head_sha(work)
    batch_branch = "livery-queue/batch-cov01"
    assert (
        write_batch_provenance(
            work,
            BatchProvenance(
                batch_id="cov01",
                branch=batch_branch,
                base_sha=sha,
                members=(1, 2),
                member_bases=("feat/pr-a", "feat/pr-b"),
            ),
            store=store,
        )
        == ""
    )

    batch_run = RunContext(
        forge="github",
        run_id="904",
        event="push",
        ref=f"refs/heads/{batch_branch}",
        head_sha=sha,
    )
    bases, target = coverage_union._record_bases(work, batch_run)
    assert target == batch_branch
    assert bases == (batch_branch, "feat-pr-a", "feat-pr-b", "main")
    assert coverage_leg._batch_extra_bases(work, batch_run) == (
        "feat-pr-a",
        "feat-pr-b",
    )
    fork_batch_run = dataclasses.replace(batch_run, is_fork_pr=True)
    assert coverage_leg._batch_extra_bases(work, fork_batch_run) == ()

    # coverage_union prefetches queue/batches on queue pushes and skips fork PRs.
    from livery.extensions.coverage import _tasks as coverage_tasks

    with monkeypatch.context() as mp:
        mp.setattr(coverage_tasks, "_root", lambda: work)
        mp.setattr("livery.extensions.coverage._union.combine_union", lambda _r, _p: ())
        mp.setattr(
            "livery.workshop._ci_context.run_context", lambda _env=None: batch_run
        )
        coverage_tasks.coverage_union()
        mp.setattr(
            "livery.workshop._ci_context.run_context", lambda _env=None: fork_batch_run
        )
        coverage_tasks.coverage_union()

    # Batch-member push to main with VerifiedPlan(kind="batch-member") fast-exits.
    tree_id = head_tree_id(work)
    main_run = RunContext(
        forge="github",
        run_id="905",
        event="push",
        ref="refs/heads/main",
        head_sha=sha,
    )
    assert (
        write_shard_plan(
            work,
            "905",
            {},
            store=store,
            verified_tree=tree_id,
            verified_branch=git.slug(batch_branch),
            verified_run="904",
            verified_kind="batch-member",
            verified_superseded=True,
        )
        == ""
    )
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context", lambda _env=None: main_run
    )
    assert coverage_union.combine_union(work, discover_packages(work)) == ()
    assert "batch-member" in capsys.readouterr().out

    # Batch-member push to main without plan/<run_id> (main-check=never) fast-exits.
    tip_tree = "e" * 40
    assert (
        stamp_batch_proved_trees(
            work,
            tip_tree=tip_tree,
            member_trees=(tree_id,),
            branch=batch_branch,
            run_id="904",
            sha=sha,
            legs=("check-ubuntu-latest-3.14",),
            store=store,
        )
        == ""
    )
    main_run_no_plan = dataclasses.replace(main_run, run_id="906")
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context", lambda _env=None: main_run_no_plan
    )
    assert coverage_union.combine_union(work, discover_packages(work)) == ()
    assert "batch-member" in capsys.readouterr().out
