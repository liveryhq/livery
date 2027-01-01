"""Phase C5: parallel repeats with distinct hash seeds and flaky detection."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery import git
from livery.extensions.pytest import _runner
from livery.git.testing import seeded
from livery.workshop._footprint import ItemReadSet
from livery.workshop._proved import shadow_select_items
from livery.workshop_sdk import RunContext

_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _desk_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _build_clone_repo(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", "-q", "-b", "main")
    repo = base / "work"
    _git(base, "clone", "-q", str(bare), str(repo))
    (repo / "workshop.toml").write_text("[workspace]\n")
    (repo / "pytest.toml").write_text("[pytest]\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed")
    _git(repo, "push", "-q", "-u", "origin", "main")


def _clone_repo(tmp_path: Path) -> Path:
    seeded(_build_clone_repo, tmp_path)
    repo = tmp_path / "work"
    return repo


# --- Refusals and helpers first ----------------------------------------------


def test_hash_seed_and_changed_test_items_helpers(tmp_path: Path) -> None:
    """Hash seeds stay distinct beyond table; non-PR / bad git returns empty set."""
    seeds = [_runner._hash_seed(i) for i in range(7)]
    assert len(set(seeds)) == 7
    assert all(s.isdigit() and int(s) > 0 for s in seeds)

    # Outside PR or without base_ref: returns empty set.
    assert _runner._changed_test_items(tmp_path, ["tests/test_a.py"], None) == set()
    push_run = RunContext("github", "1", "push", "refs/heads/main", base_ref="main")
    assert _runner._changed_test_items(tmp_path, ["tests/test_a.py"], push_run) == set()

    # Non-git directory: git diff exits non-zero -> fails safe to empty set.
    pr_run = RunContext(
        "github", "2", "pull_request", "refs/pull/1/merge", base_ref="main"
    )
    assert _runner._changed_test_items(tmp_path, ["tests/test_a.py"], pr_run) == set()

    # Real PR branch with a changed test file.
    repo = _clone_repo(tmp_path / "r")
    _git(repo, "checkout", "-q", "-b", "feat/add-test")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_new.py").write_text("def test_ok(): assert True\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add test")
    found = _runner._changed_test_items(
        repo, ["tests/test_new.py", "tests/test_old.py"], pr_run
    )
    assert found == frozenset({"tests/test_new.py"})

    # Explicitly passes env=dict(os.environ) so footman's popen injector never errors.
    real_run = subprocess.run
    seen_envs: list[object] = []

    def _spy(*args: Any, **kwargs: Any) -> Any:
        seen_envs.append(kwargs.get("env"))
        return real_run(*args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(subprocess, "run", _spy)
        assert _runner._changed_test_items(
            repo, ["tests/test_new.py"], pr_run
        ) == frozenset({"tests/test_new.py"})
    assert len(seen_envs) == 1 and isinstance(seen_envs[0], dict)


def test_aggregate_repeats_handles_all_skipped_and_flaky() -> None:
    """_aggregate_repeats preserves skipped, clean green, and flaky outcomes."""
    rs = ItemReadSet(files={"t.py": "1" * 64})
    skip1 = _runner.ItemOutcome("t.py", 5, False, "skipped", "", "", None, 0.1)
    skip2 = _runner.ItemOutcome("t.py", 5, False, "skipped", "", "", None, 0.2)
    agg_skip = _runner._aggregate_repeats([skip1, skip2])
    assert agg_skip.verdict == "skipped"
    assert agg_skip.collected is False
    assert agg_skip.flaky is False

    green = _runner.ItemOutcome("t.py", 0, True, "green", "ok", "", rs, 0.1)
    red = _runner.ItemOutcome("t.py", 1, True, "red", "fail", "err", rs, 0.2)
    agg_flaky = _runner._aggregate_repeats([green, red])
    assert agg_flaky.verdict == "red"
    assert agg_flaky.flaky is True
    assert agg_flaky.repeats == 2
    assert agg_flaky.repeat_verdicts == ("green", "red")

    merged_fb = _runner._union_read_sets(
        [
            ItemReadSet(
                files={"a.py": "1" * 64},
                unrecorded=True,
                fallback_fingerprint="fp-1",
            ),
            ItemReadSet(
                files={"b.py": "2" * 64},
                unrecorded=True,
                fallback_fingerprint="fp-2",
            ),
        ]
    )
    assert merged_fb.unrecorded is True
    assert merged_fb.fallback_fingerprint == "fp-1"


def test_run_items_ignores_workspace_suite_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_items proceeds cleanly if workspace_suite raises ValueError/OSError."""

    def _boom(_root: Path) -> object:
        raise ValueError("broken root contract")

    monkeypatch.setattr(_runner, "workspace_suite", _boom)
    monkeypatch.setattr(
        _runner,
        "_run_one_item",
        lambda root, item, scratch, **kwargs: _runner.ItemOutcome(
            item, 0, True, "green", "", "", None, 0.01
        ),
    )
    outcomes = _runner.run_items(
        tmp_path, ["tests/test_a.py"], max_workers=1, record=False
    )
    assert [o.verdict for o in outcomes] == ["green"]


# --- Acceptance: repeats with distinct seeds catch a flaky test on PR --------


def test_changed_clean_item_runs_with_distinct_hash_seeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeated clean item runs with distinct PYTHONHASHSEEDs."""
    for marker in ("CI", "GITHUB_ACTIONS", "GITEA_ACTIONS", "GITLAB_CI"):
        monkeypatch.delenv(marker, raising=False)
    repo = _clone_repo(tmp_path)
    seed_log = tmp_path / "seeds.txt"
    (repo / "tests").mkdir()
    item = "tests/test_clean.py"
    (repo / item).write_text(
        "import os\n"
        "from pathlib import Path\n\n"
        "def test_seed():\n"
        f"    with Path({str(seed_log)!r}).open('a', encoding='utf-8') as f:\n"
        "        f.write(os.environ.get('PYTHONHASHSEED', '') + '\\n')\n"
        "    assert True\n"
    )
    store = _desk_store(repo)

    # Run in serial mode (workers=1) with 3 repeats.
    outcomes = _runner.run_items(
        repo,
        [item],
        max_workers=1,
        record=True,
        local=True,
        store=store,
        repeat_items=frozenset({item}),
        repeat_count=3,
    )
    assert len(outcomes) == 1
    assert outcomes[0].verdict == "green"
    assert outcomes[0].repeats == 3
    assert outcomes[0].flaky is False
    seen_seeds = [s for s in seed_log.read_text().splitlines() if s]
    assert len(seen_seeds) == 3
    assert len(set(seen_seeds)) == 3

    # Verify proved store accumulated 3 green counts and item is proved!
    sel, why = shadow_select_items(repo, [item], step="test.pytest", store=store)
    assert why == ""
    assert sel.skipped == (item,)


def test_flaky_test_fails_one_in_two_and_is_caught_in_its_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A test failing on half of PYTHONHASHSEEDs is caught and flagged flaky on PR."""
    repo = _clone_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feat/flaky-pr")
    (repo / "tests").mkdir()
    item = "tests/test_flaky_half.py"
    # Fails on even thousands digit of _REPEAT_SEEDS (2017, 4057) -> 3 green, 2 red.
    (repo / item).write_text(
        "import os\n\n"
        "def test_half_flaky():\n"
        "    seed = int(os.environ.get('PYTHONHASHSEED', '1001'))\n"
        "    assert (seed // 1000) % 2 == 1\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add flaky test")

    pr_run = RunContext(
        "github",
        "7301",
        "pull_request",
        "refs/pull/99/merge",
        head_sha="a" * 40,
        base_ref="main",
        head_ref="feat/flaky-pr",
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    store = _ci_store(repo)
    monkeypatch.setattr(_runner, "ci_run", lambda: pr_run)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    failures = _runner.ci_item_runner(
        dirs=("tests",),
        root=repo,
        env=dict(os.environ),
        serial=False,
    )
    out = capsys.readouterr().out
    assert "repeating 1 changed item(s) 5x with distinct PYTHONHASHSEED" in out
    assert "flaky: tests/test_flaky_half.py passed 3/5 repeats, failed 2/5" in out
    assert failures == ["tests/test_flaky_half.py (flaky: 3/5 green)"]

    # Bundle the leg artifact and run gate's fold_run to flush spooled proved rows.
    from livery.workshop import _fold, _metrics

    monkeypatch.setattr("livery.workshop._fold.state_store", lambda root: store)
    _lines, put_why = _metrics.put_leg(
        repo,
        pr_run,
        job="check (ubuntu-latest, 3.14)",
        label=pr_run.leg,
        trace=repo / "none.json",
    )
    assert put_why == ""
    _fold.fold_run(repo, pr_run, folders={})

    # The proved store now flags the item flaky and refuses to skip it.
    sel, why = shadow_select_items(
        repo, [item], step="test.pytest", run=pr_run, store=store
    )
    assert why == ""
    assert sel.selected == (item,)
    assert sel.reasons[item] == "flaky"
    assert json.dumps(sel.reasons)  # JSON-serializable for measures
