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
