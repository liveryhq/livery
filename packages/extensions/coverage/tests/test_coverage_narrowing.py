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
from livery.workshop._shard import write_plan_meta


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
        'name = "demo-site"\n[ci]\nplatform-neutral = true\n',
        encoding="utf-8",
    )
    core = work / "packages" / "core"
    core.mkdir(parents=True)
    (core / "workshop.toml").write_text(
        'name = "demo-core"\n',
        encoding="utf-8",
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


@pytest.mark.parametrize(
    ("tier", "skip_docs"),
    [("no-check", True), ("no-check", False)],
)
def test_combine_union_skips_cleanly_for_no_check_prs(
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
    assert write_plan_meta(
        work,
        "901",
        {},
        narrowed_tier=tier,
        narrowed_tree=tree_id,
        skip_check=True,
        skip_docs=skip_docs,
    ).is_file()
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
    assert write_plan_meta(
        work,
        "902",
        {"test-ubuntu-latest-3.14": 1},
        narrowed_tier="platform-neutral",
        narrowed_tree=tree_id,
    ).is_file()

    every, due = coverage_union.expected_legs(work, pr_run)
    assert every == [
        "test-ubuntu-latest-3.14",
        "test-macos-latest-3.14",
        "test-windows-latest-3.14",
    ]
    assert due == ["test-ubuntu-latest-3.14"]

    # Platform-neutral livery-queue/* push also honors plan-meta narrowing.
    queue_run = RunContext(
        forge="github",
        run_id="902",
        event="push",
        ref="refs/heads/livery-queue/batch-neutral01",
        head_sha=git.head_sha(work),
    )
    every_q, due_q = coverage_union.expected_legs(work, queue_run)
    assert every_q == every
    assert due_q == ["test-ubuntu-latest-3.14"]

    # Stale tree mismatch falls open to all configured pull-request legs.
    assert write_plan_meta(
        work,
        "903",
        {"test-ubuntu-latest-3.14": 1},
        narrowed_tier="platform-neutral",
        narrowed_tree="0" * 40,
    ).is_file()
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
        write_batch_provenance,
    )
    from livery.workshop._proved import stamp_batch_proved_trees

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
    assert write_plan_meta(
        work,
        "905",
        {},
        verified_tree=tree_id,
        verified_branch=git.slug(batch_branch),
        verified_run="904",
        verified_kind="batch-member",
        verified_superseded=True,
    ).is_file()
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
            legs=("test-ubuntu-latest-3.14",),
        )
        == ""
    )
    main_run_no_plan = dataclasses.replace(main_run, run_id="906")
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context", lambda _env=None: main_run_no_plan
    )
    assert coverage_union.combine_union(work, discover_packages(work)) == ()
    assert "batch-member" in capsys.readouterr().out


def test_closure_id_ignores_strict_dependency_tests_and_docs(tmp_path: Path) -> None:
    """Editing a dependency's tests/ or docs/ leaves downstream closure_id unchanged."""
    from livery.extensions.coverage import _record as coverage_record
    from livery.workshop import Edge, Package

    work, _store = _make_repo(tmp_path)
    base_dir = work / "packages" / "base"
    (base_dir / "src").mkdir(parents=True)
    (base_dir / "tests").mkdir(parents=True)
    (base_dir / "docs").mkdir(parents=True)
    (base_dir / "src" / "core.py").write_text("X = 1\n", encoding="utf-8")
    (base_dir / "tests" / "test_core.py").write_text("assert True\n", encoding="utf-8")
    (base_dir / "docs" / "index.md").write_text("# base\n", encoding="utf-8")

    app_dir = work / "packages" / "app"
    (app_dir / "src").mkdir(parents=True)
    (app_dir / "tests").mkdir(parents=True)
    (app_dir / "src" / "app.py").write_text("Y = 2\n", encoding="utf-8")
    (app_dir / "tests" / "test_app.py").write_text("assert True\n", encoding="utf-8")

    only_tests_dep = work / "packages" / "tests-only"
    (only_tests_dep / "tests").mkdir(parents=True)
    (only_tests_dep / "tests" / "test_it.py").write_text("pass\n", encoding="utf-8")

    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "feat: add base and app")

    base_pkg = Package(
        name="base", path="packages/base", directory=base_dir, depends=()
    )
    only_tests_pkg = Package(
        name="tests-only",
        path="packages/tests-only",
        directory=only_tests_dep,
        depends=(),
    )
    app_pkg = Package(
        name="app",
        path="packages/app",
        directory=app_dir,
        depends=(
            Edge(path="packages/base", kind="runtime", floor="0.1.0"),
            Edge(path="packages/tests-only", kind="runtime", floor="0.1.0"),
        ),
    )
    pkgs = (base_pkg, only_tests_pkg, app_pkg)

    base_before = coverage_record.closure_id(work, pkgs, base_pkg)
    app_before = coverage_record.closure_id(work, pkgs, app_pkg)

    # Editing base's tests/ and docs/ changes base's own closure_id, NOT app's!
    (base_dir / "tests" / "test_core.py").write_text(
        "assert 1 == 1\n", encoding="utf-8"
    )
    (base_dir / "docs" / "index.md").write_text("# updated\n", encoding="utf-8")
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "test: edit base tests and docs")
    assert coverage_record.closure_id(work, pkgs, base_pkg) != base_before
    assert coverage_record.closure_id(work, pkgs, app_pkg) == app_before

    # Editing base's src/ DOES change app's closure_id!
    (base_dir / "src" / "core.py").write_text("X = 2\n", encoding="utf-8")
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "feat: change base src")
    assert coverage_record.closure_id(work, pkgs, app_pkg) != app_before

    # Missing strict dependency refuses cleanly.
    ghost_dep = Package(
        name="ghost",
        path="packages/ghost",
        directory=work / "packages/ghost",
        depends=(),
    )
    bad_app = Package(
        name="app",
        path="packages/app",
        directory=app_dir,
        depends=(Edge(path="packages/ghost", kind="runtime", floor="0.1.0"),),
    )
    with pytest.raises(git.GitError, match="HEAD holds no packages/ghost"):
        coverage_record.closure_id(work, (ghost_dep, bad_app), bad_app)


def test_persist_partial_legs_saves_passing_branch_records_without_clobbering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """ci.fold.partial persists passing legs to PR branch record, never main/forks."""
    import json

    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    from livery.extensions.coverage import _format as coverage_format
    from livery.extensions.coverage import _leg as coverage_leg
    from livery.extensions.coverage import _record as coverage_record

    work, store = _make_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    sha = git.head_sha(work)
    mac_leg = "test-macos-latest-3.14"

    unit_path = "packages/site/tests/test_site.py"
    part = coverage_format.Part(
        unit=unit_path,
        measurer=coverage_format.Measurer("pytest"),
        files={
            "packages/site/src/a.py": coverage_format.Entry(
                digest="d" * 40,
                statements=frozenset({1}),
                counts={1: 1},
            )
        },
        contexts=("test_a",),
    )
    stored_unit = coverage_leg._stored_unit([part], unit_path, "a" * 64, "100", sha)
    cov_payload = {
        "schema": 1,
        "leg": mac_leg,
        "scope": "affected",
        "packages": ["packages/site"],
        "run": "100",
        "forge": "github",
        "units": {unit_path: coverage_record.unit_fields(stored_unit)},
        "facts": coverage_record.units_facts([stored_unit]),
    }
    leg_dir = work / ".workshop" / "run-legs" / git.slug(mac_leg)
    leg_dir.mkdir(parents=True, exist_ok=True)
    (leg_dir / coverage_record.RUN_FILE).write_text(
        json.dumps(cov_payload), encoding="utf-8"
    )

    assert "coverage" in coverage_union.partial_persisters(work)

    # Guardrails: main push and fork PR never write partial records.
    main_run = RunContext("github", "100", "push", "refs/heads/main", sha)
    fork_run = RunContext(
        "github",
        "100",
        "pull_request",
        "refs/pull/1/merge",
        sha,
        head_ref="feat/x",
        is_fork_pr=True,
    )
    coverage_union.persist_partial_legs(work, main_run, (mac_leg,))
    coverage_union.persist_partial_legs(work, fork_run, (mac_leg,))
    assert coverage_record.recorded(work, leg=mac_leg, base="feat/x").units == {}

    # PR branch persists passing macOS leg cleanly.
    pr_run = RunContext(
        "github",
        "100",
        "pull_request",
        "refs/pull/1/merge",
        sha,
        base_ref="main",
        head_ref="feat/x",
        pull_request=1,
    )
    coverage_union.persist_partial_legs(work, pr_run, (mac_leg,))
    out = capsys.readouterr().out
    assert "coverage record (partial): feat/x/test-macos-latest-3.14: saved 1" in out
    rec = coverage_record.recorded(work, leg=mac_leg, base="feat/x")
    assert unit_path in rec.units and rec.units[unit_path].run == "100"

    # Same closure is skipped even for a newer run id (avoids redundant writes).
    same_closure_newer = dataclasses.replace(pr_run, run_id="101")
    with monkeypatch.context() as mp:
        mp.setattr(
            coverage_record,
            "put_record",
            lambda *_a, **_kw: pytest.fail("unchanged closure should not write"),
        )
        coverage_union.persist_partial_legs(work, same_closure_newer, (mac_leg,))
    assert capsys.readouterr().out == ""

    # Unit-level helper checks: missing, same closure, and run-id ordering.
    newer_unit = dataclasses.replace(stored_unit, closure="b" * 64)
    assert (
        coverage_union._should_persist_unit(rec, unit_path, stored_unit, "101") is False
    )
    assert (
        coverage_union._should_persist_unit(rec, unit_path, newer_unit, "abc") is True
    )
    assert coverage_union._should_persist_unit(rec, unit_path, newer_unit, "") is True
    assert (
        coverage_union._should_persist_unit(rec, unit_path, newer_unit, "99") is False
    )
    assert (
        coverage_union._should_persist_unit(rec, unit_path, newer_unit, "101") is True
    )

    # Write a new closure payload on disk so older-run and put-refusal paths run.
    cov_payload["units"] = {unit_path: coverage_record.unit_fields(newer_unit)}
    cov_payload["facts"] = coverage_record.units_facts([newer_unit])
    (leg_dir / coverage_record.RUN_FILE).write_text(
        json.dumps(cov_payload), encoding="utf-8"
    )

    # Older run id (99 < 100) must NOT clobber newer run 100 even at a new closure.
    older_run = dataclasses.replace(pr_run, run_id="99")
    coverage_union.persist_partial_legs(work, older_run, (mac_leg,))
    assert (
        coverage_record.recorded(work, leg=mac_leg, base="feat/x").units[unit_path].run
        == "100"
    )

    # Non-matching platform list or unreadable run_legs / own record / put failure.
    coverage_union.persist_partial_legs(work, pr_run, ("test-ubuntu-latest-3.14",))
    with monkeypatch.context() as mp:
        mp.setattr(coverage_record, "run_legs", lambda _r, _run: ([], "boom"))
        coverage_union.persist_partial_legs(work, pr_run, (mac_leg,))
    with monkeypatch.context() as mp:
        mp.setattr(
            coverage_record,
            "recorded",
            lambda _r, **_kw: coverage_record.Record({}, failed=True, reason="err"),
        )
        coverage_union.persist_partial_legs(work, pr_run, (mac_leg,))
    with monkeypatch.context() as mp:
        mp.setattr(coverage_record, "put_record", lambda *_a, **_kw: "push refused")
        coverage_union.persist_partial_legs(work, pr_run, (mac_leg,))
        assert "not written (push refused)" in capsys.readouterr().out


def test_planned_top_up_items_reports_uncached_items_for_shard_sizing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ci.leg.extra-items reports uncached per-item units beyond gate selection."""
    from livery.extensions.coverage import _leg as coverage_leg
    from livery.workshop import Package

    work, store = _make_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    sha = git.head_sha(work)
    mac_leg = "test-macos-latest-3.14"

    pkg_dir = work / "packages" / "site"
    (pkg_dir / "tests").mkdir(parents=True, exist_ok=True)
    item_a = "packages/site/tests/test_a.py"
    item_b = "packages/site/tests/test_b.py"
    (work / item_a).write_text("def test_a(): pass\n", encoding="utf-8")
    (work / item_b).write_text("def test_b(): pass\n", encoding="utf-8")
    pkg = Package(
        name="demo-site",
        path="packages/site",
        directory=pkg_dir,
        depends=(),
        extensions=("python",),
        test_selection="on",
    )

    assert "coverage" in coverage_leg.extra_items_providers(work)
    assert (
        coverage_leg.planned_top_up_items(
            work,
            leg=mac_leg,
            suites=(pkg,),
            selected=frozenset(),
            skipped_fingerprints={},
            scope="full",
            scope_packages=(),
            run=None,
            extra_bases=(),
        )
        == ()
    )

    pr_run = RunContext(
        "github",
        "200",
        "pull_request",
        "refs/pull/2/merge",
        sha,
        base_ref="main",
        head_ref="feat/topup",
        pull_request=2,
    )
    from livery.workshop import _queries

    real_answer = _queries.answer
    monkeypatch.setattr("livery.extensions.coverage._parts.native", lambda _p: False)
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda target, query: (
            {"test.pytest": lambda _u: (item_a, item_b)}
            if query.name == "ci.test-items"
            else real_answer(target, query)
        ),
    )
    # When all items are already selected, planned_top_up_items returns ().
    assert (
        coverage_leg.planned_top_up_items(
            work,
            leg=mac_leg,
            suites=(pkg,),
            selected=frozenset({item_a, item_b}),
            skipped_fingerprints={},
            scope="full",
            scope_packages=(),
            run=pr_run,
            extra_bases=(),
        )
        == ()
    )
    # When item_b was skipped by proved but missing in coverage store, report it!
    extra = coverage_leg.planned_top_up_items(
        work,
        leg=mac_leg,
        suites=(pkg,),
        selected=frozenset({item_a}),
        skipped_fingerprints={item_b: "f" * 64},
        scope="affected",
        scope_packages=("packages/site",),
        run=pr_run,
        extra_bases=(),
    )
    assert extra == (item_b,)

    # Queue branch & fork PR paths work cleanly too.
    queue_run = RunContext(
        "github", "201", "push", "refs/heads/livery-queue/batch-1", sha
    )
    assert coverage_leg.planned_top_up_items(
        work,
        leg=mac_leg,
        suites=(pkg,),
        selected=frozenset({item_a}),
        skipped_fingerprints={item_b: "f" * 64},
        scope="affected",
        scope_packages=(),
        run=queue_run,
        extra_bases=(),
    ) == (item_b,)


def test_planned_top_up_items_reports_whole_packages_and_quiet_unrecorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Whole-package suites missing on narrowed legs are reported quietly."""
    from livery.extensions.coverage import _leg as coverage_leg
    from livery.extensions.coverage import _record as coverage_record
    from livery.workshop import Package

    work, store = _make_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    sha = git.head_sha(work)
    mac_leg = "test-macos-latest-3.14"

    pkg_dir = work / "packages" / "whole"
    (pkg_dir / "tests").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "tests" / "test_w.py").write_text("def test_w(): pass\n", "utf-8")
    whole_pkg = Package(
        name="demo-whole",
        path="packages/whole",
        directory=pkg_dir,
        depends=(),
        extensions=("python",),
        test_selection="off",
    )
    pr_run = RunContext(
        "github",
        "202",
        "pull_request",
        "refs/pull/3/merge",
        sha,
        base_ref="main",
        head_ref="feat/whole",
        pull_request=3,
    )
    # Full scope ignores whole-package candidates (early return).
    assert (
        coverage_leg.planned_top_up_items(
            work,
            leg=mac_leg,
            suites=(whole_pkg,),
            selected=frozenset(),
            skipped_fingerprints={},
            scope="full",
            scope_packages=(),
            run=pr_run,
            extra_bases=(),
        )
        == ()
    )
    # Affected scope reports unrecorded whole-package suite without printing.
    git.run(work, "add", "packages/whole")
    git.run(work, "commit", "-m", "add whole")
    capsys.readouterr()
    assert coverage_leg.planned_top_up_items(
        work,
        leg=mac_leg,
        suites=(whole_pkg,),
        selected=frozenset(),
        skipped_fingerprints={},
        scope="affected",
        scope_packages=(),
        run=pr_run,
        extra_bases=(),
    ) == ("packages/whole",)
    assert capsys.readouterr().out == ""

    # quiet=True also silences unrecorded() for unlabelled legs and GitError.
    no_leg_run = RunContext("github", "203", "pull_request", "refs/pull/4/merge", sha)
    assert coverage_leg.unrecorded(
        work, no_leg_run, (whole_pkg,), (whole_pkg,), bases=("main",), quiet=True
    ) == (whole_pkg,)
    assert capsys.readouterr().out == ""

    def _boom(*_a: object, **_kw: object) -> str:
        raise git.GitError("no object")

    monkeypatch.setattr(coverage_record, "closure_id", _boom)
    assert coverage_leg.unrecorded(
        work,
        RunContext(
            "github",
            "204",
            "pull_request",
            "refs/pull/5/merge",
            sha,
            leg=mac_leg,
        ),
        (whole_pkg,),
        (whole_pkg,),
        bases=("main",),
        quiet=True,
    ) == (whole_pkg,)
    assert capsys.readouterr().out == ""


def test_recorded_load_facts_false_skips_facts_reads_and_validates_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """load_facts=False skips facts blob reads while still rejecting missing facts."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    from livery.extensions.coverage import _format as coverage_format
    from livery.extensions.coverage import _leg as coverage_leg
    from livery.extensions.coverage import _record as coverage_record

    work, store = _make_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    sha = git.head_sha(work)
    leg = "test-macos-latest-3.14"
    run = RunContext(
        "github",
        "300",
        "pull_request",
        "refs/pull/3/merge",
        sha,
        base_ref="main",
        head_ref="feat/facts",
        pull_request=3,
    )

    unit_path = "packages/site/tests/test_site.py"
    part = coverage_format.Part(
        unit=unit_path,
        measurer=coverage_format.Measurer("pytest"),
        files={
            "packages/site/src/a.py": coverage_format.Entry(
                digest="d" * 40,
                statements=frozenset({1, 2}),
                counts={1: 1, 2: 0},
            )
        },
        contexts=("test_a",),
    )
    stored_unit = coverage_leg._stored_unit([part], unit_path, "c" * 64, "300", sha)
    assert (
        coverage_record.put_record(
            work, run, leg=leg, fresh={unit_path: stored_unit}, base="feat/facts"
        )
        == ""
    )

    with monkeypatch.context() as mp:
        mp.setattr(
            coverage_record,
            "_read_facts",
            lambda *_a, **_kw: pytest.fail("_read_facts should not run"),
        )
        rec = coverage_record.recorded(
            work, leg=leg, base="feat/facts", load_facts=False
        )
    assert not rec.failed and not rec.skipped
    assert rec.units[unit_path].closure == "c" * 64
    assert rec.facts == {}
    assert rec.held_facts

    # Removing the facts blob from the git ref must still invalidate the row.
    ref = coverage_record.record_ref(leg, "feat/facts")
    assert (
        git.put(store, ref, {}, message="drop facts", remove=list(rec.held_facts)) == ""
    )
    missing_rec = coverage_record.recorded(
        work, leg=leg, base="feat/facts", load_facts=False
    )
    assert not missing_rec.failed
    assert missing_rec.units == {}
    assert len(missing_rec.skipped) == 1


def test_leg_sizes_cache_and_top_up_early_exit_and_item_fetches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`sizes` caches shared facts sizes and skips bare re-dumps without contexts."""
    from livery.extensions.coverage import _format as coverage_format
    from livery.extensions.coverage import _leg as coverage_leg
    from livery.extensions.coverage import _record as coverage_record
    from livery.workshop import LegScope, Package

    # 1. Unit without recorded contexts or `reached` skips `_without_tests`, and
    #    `facts_sizes` caches per-fact byte/gzip lengths across units (ignoring
    #    missing facts entries).
    part_no_ctx = coverage_format.Part(
        unit="packages/site",
        measurer=coverage_format.Measurer("gcov", counts=coverage_format.COUNTS),
        files={
            "packages/site/src/a.c": coverage_format.Entry(
                digest="d" * 40,
                statements=frozenset({1, 2}),
                counts={1: 3},
            )
        },
    )
    u1 = coverage_leg._stored_unit(
        [part_no_ctx], "packages/site", "k" * 64, "1", "a" * 40
    )
    # Also exercise `reached` detection when `contexts` is empty on a crafted raw part,
    # and missing `name not in unit.facts` handling.
    u_reached_only = coverage_record.Unit(
        "packages/site",
        "k" * 64,
        "1",
        "a" * 40,
        parts=(
            {
                "format": 3,
                "contexts": [],
                "files": {
                    "packages/site/src/a.c": {
                        "digest": "d" * 40,
                        "facts": "missing_fact",
                        "reached": {"sets": [], "lines": []},
                    }
                },
            },
        ),
        facts={},
    )
    assert coverage_leg._has_recorded_tests(u1.parts) is False
    assert coverage_leg._has_recorded_tests(u_reached_only.parts) is True
    assert coverage_leg.sizes(u_reached_only)[4:] == (0, 0)

    from livery.extensions.coverage import _format as coverage_format

    facts_cache: dict[str, tuple[int, int]] = {}
    ft_calls = 0
    real_ft = coverage_format.facts_text

    def _counting_ft(f: dict[str, object]) -> str:
        nonlocal ft_calls
        ft_calls += 1
        return real_ft(f)

    monkeypatch.setattr("livery.extensions.coverage._leg.facts_text", _counting_ft)
    s1 = coverage_leg.sizes(u1, facts_sizes=facts_cache)
    s2 = coverage_leg.sizes(u1, facts_sizes=facts_cache)
    assert s1 == s2 and s1[2:4] == (0, 0)
    assert ft_calls == 1

    # 2. `top_up` returns early with 0 `remote_snapshot` opens when an `affected`
    #    leg already named all suites, and brings `proved/<base>/` when unsharded
    #    item candidates exist (falling back to `record_prefixes` when `run.leg` is "").
    work, store = _make_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    sha = git.head_sha(work)
    pkg_dir = work / "packages" / "site"
    (pkg_dir / "tests").mkdir(parents=True, exist_ok=True)
    item_a = "packages/site/tests/test_a.py"
    (work / item_a).write_text("def test_a(): pass\n", encoding="utf-8")
    pkg_off = Package(
        name="demo-site",
        path="packages/site",
        directory=pkg_dir,
        depends=(),
        extensions=("python",),
        test_selection="off",
    )
    pr_run = RunContext(
        "github",
        "310",
        "pull_request",
        "refs/pull/4/merge",
        sha,
        base_ref="main",
        head_ref="feat/early",
        leg="test-ubuntu-latest-3.14",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda *_a: pr_run)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    snapshots: list[tuple[str, ...]] = []
    from contextlib import contextmanager

    @contextmanager
    def _spy_snap(_s: object, *, fetch: tuple[str, ...] = (), **_kw: object):
        snapshots.append(tuple(fetch))
        yield None

    monkeypatch.setattr(git, "remote_snapshot", _spy_snap)
    all_named = LegScope("affected", ("packages/site",), leg="test-ubuntu-latest-3.14")
    assert coverage_leg.top_up(work, (pkg_off,), all_named) == all_named
    assert snapshots == []

    # Unlabelled leg fallback + unsharded item candidates fetch `proved/<base>/`.
    pkg_on = Package(
        name="demo-site",
        path="packages/site",
        directory=pkg_dir,
        depends=(),
        extensions=("python",),
        test_selection="on",
    )
    monkeypatch.setattr("livery.extensions.coverage._parts.native", lambda _p: False)
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda _r, _q: {"test.pytest": lambda _u: (item_a,)},
    )
    monkeypatch.setattr("livery.workshop.run_phase_over", lambda *_a, **_kw: None)
    unlabelled_run = RunContext(
        "github",
        "311",
        "pull_request",
        "refs/pull/4/merge",
        sha,
        base_ref="main",
        head_ref="feat/early",
        leg="",
    )
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context", lambda *_a: unlabelled_run
    )
    nothing_marker = LegScope("nothing", (), leg="")
    coverage_leg.top_up(work, (pkg_on,), nothing_marker)
    assert len(snapshots) == 1
    assert "proved/feat-early/" in snapshots[0]
    assert git.NAMESPACE + "proved-parts/coverage/feat-early/" in snapshots[0]


def test_stateless_pr_skips_store_io_and_absent_leg_bridges_selection_flips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Stateless PRs do 0 store fetches/pushes; ABSENT legs bridge selection flips."""
    import json

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    from livery.extensions.coverage import _format as coverage_format
    from livery.extensions.coverage import _leg as coverage_leg
    from livery.extensions.coverage import _record as coverage_record

    work, store = _make_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    pkg_dir = work / "packages" / "site"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "tests").mkdir(parents=True, exist_ok=True)
    src_rel = "packages/site/src/a.py"
    src_bytes = b"x = 1\ny = 2\n"
    (work / src_rel).write_bytes(src_bytes)
    src_digest = coverage_format.digest(src_bytes)
    item_a = "packages/site/tests/test_a.py"
    item_b = "packages/site/tests/test_b.py"
    (work / item_a).write_text("def test_a(): pass\n", encoding="utf-8")
    (work / item_b).write_text("def test_b(): pass\n", encoding="utf-8")
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "site"\nversion = "0.1.0"\n'
    )
    (pkg_dir / "workshop.toml").write_text('name = "site"\n')
    for stateless_policy in ("always", "if-unproved"):
        (work / "workshop.toml").write_text(
            '[workspace]\nname = "demo"\nextensions = ["python"]\n\n'
            f'[ci]\nrunners = ["ubuntu-latest"]\nmain-check = "{stateless_policy}"\n'
            "affected-legs = false\n\n"
            '[tests]\nselection = "off"\n',
            encoding="utf-8",
        )
        from livery.workshop import discover_packages

        pkgs_off = discover_packages(work)
        assert coverage_union._workspace_uses_selective_parts(work, pkgs_off) is False

    # Contrast checks on `_workspace_uses_selective_parts`:
    for variant in (
        '[workspace]\nname = "d"\nextensions = ["python"]\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n'
        'main-check = "always"\naffected-legs = true\n[tests]\nselection = "off"\n',
        '[workspace]\nname = "d"\nextensions = ["python"]\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n'
        'main-check = "always"\n[tests]\nselection = "on"\n',
        '[workspace]\nname = "d"\nextensions = ["python", "queue"]\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n'
        'main-check = "never"\n[tests]\nselection = "off"\n',
        '[workspace]\nname = "d"\nextensions = ["python"]\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n'
        'optional-runners = ["gpu"]\nmain-check = "if-unproved"\n'
        '[tests]\nselection = "off"\n',
    ):
        (work / "workshop.toml").write_text(variant, encoding="utf-8")
        assert (
            coverage_union._workspace_uses_selective_parts(
                work, discover_packages(work)
            )
            is True
        )

    # Optional runner check too (targeted -> True, untargeted -> False):
    (pkg_dir / "workshop.toml").write_text('[ci]\nrunners = ["ubuntu-latest", "gpu"]\n')
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n'
        'optional-runners = ["gpu"]\nmain-check = "always"\n'
        '[tests]\nselection = "off"\n'
    )
    assert (
        coverage_union._workspace_uses_selective_parts(work, discover_packages(work))
        is True
    )
    (pkg_dir / "workshop.toml").unlink()
    assert (
        coverage_union._workspace_uses_selective_parts(work, discover_packages(work))
        is False
    )

    # Restore clean stateless PR workspace and prove 0 store fetches/pushes:
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\nmain-check = "always"\n'
        "affected-legs = false\n\n"
        '[tests]\nselection = "off"\n',
        encoding="utf-8",
    )
    pkgs_off = discover_packages(work)
    sha = git.head_sha(work)
    ubu_leg = "test-ubuntu-latest-3.14"
    mac_leg = "test-macos-latest-3.14"
    pr_run = RunContext(
        "github",
        "400",
        "pull_request",
        "refs/pull/7/merge",
        sha,
        base_ref="main",
        head_ref="feat/stateless",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda *_a: pr_run)

    part_ubu = coverage_format.Part(
        unit="packages/site",
        measurer=coverage_format.Measurer("coverage.py"),
        files={
            src_rel: coverage_format.Entry(
                digest=src_digest,
                statements=frozenset({1, 2}),
                counts={1: 1},
            )
        },
    )
    unit_ubu = coverage_leg._stored_unit(
        [part_ubu], "packages/site", "c1" * 32, "400", sha
    )
    leg_dir = work / ".workshop" / "run-legs" / git.slug(ubu_leg)
    leg_dir.mkdir(parents=True, exist_ok=True)
    (leg_dir / coverage_record.RUN_FILE).write_text(
        json.dumps(
            {
                "schema": 1,
                "leg": ubu_leg,
                "scope": "full",
                "packages": [],
                "run": "400",
                "forge": "github",
                "units": {"packages/site": coverage_record.unit_fields(unit_ubu)},
                "facts": coverage_record.units_facts([unit_ubu]),
            }
        ),
        encoding="utf-8",
    )

    with monkeypatch.context() as mp:
        mp.setattr(
            coverage_union,
            "_preload_records",
            lambda *_a, **_kw: pytest.fail("stateless PR must not preload records"),
        )
        mp.setattr(
            coverage_union,
            "_moved_on",
            lambda *_a, **_kw: pytest.fail("stateless PR must not fetch branch head"),
        )
        mp.setattr(
            coverage_record,
            "put_record",
            lambda *_a, **_kw: pytest.fail("stateless PR must not push proved-parts"),
        )
        # Invalid package contract fallback in persist_partial_legs is also safe:
        coverage_union.persist_partial_legs(work, pr_run, (ubu_leg,))
        assert coverage_union.combine_union(work, pkgs_off) == pkgs_off
    out = capsys.readouterr().out
    assert "skipped, selective CI and proved-tree promotion are off" in out

    # Also cover invalid discovery fallback inside `persist_partial_legs`:
    with monkeypatch.context() as mp:
        mp.setattr(
            "livery.workshop.discover_packages",
            lambda _r: (_ for _ in ()).throw(ValueError("broken")),
        )
        coverage_union.persist_partial_legs(work, pr_run, (ubu_leg,))

    # 2. ABSENT leg transition `"on" -> "off"`: `main` on `macos-latest` holds per-item
    #    rows covering line 2 (darwin-only), while PR runs `ubuntu-latest` with
    #    `selection = "off"` (covering line 1). Both lines union to 100%!
    main_push = RunContext("github", "399", "push", "refs/heads/main", sha)
    mac_item_part_a = coverage_format.Part(
        unit=item_a,
        measurer=coverage_format.Measurer("coverage.py"),
        files={
            src_rel: coverage_format.Entry(
                digest=src_digest,
                statements=frozenset({1, 2}),
                counts={2: 1},
            )
        },
    )
    mac_item_part_b = coverage_format.Part(
        unit=item_b,
        measurer=coverage_format.Measurer("coverage.py"),
        files={
            src_rel: coverage_format.Entry(
                digest=src_digest,
                statements=frozenset({1, 2}),
                counts={2: 1},
            )
        },
    )
    mac_ua = coverage_leg._stored_unit([mac_item_part_a], item_a, "ca" * 32, "399", sha)
    mac_ub = coverage_leg._stored_unit([mac_item_part_b], item_b, "cb" * 32, "399", sha)
    assert (
        coverage_record.put_record(
            work,
            main_push,
            leg=mac_leg,
            fresh={item_a: mac_ua, item_b: mac_ub},
            base="main",
        )
        == ""
    )

    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n\n'
        '[tests]\nselection = "off"\n',
        encoding="utf-8",
    )
    from livery.workshop._shard import write_plan_meta

    write_plan_meta(work, pr_run.run_id, {ubu_leg: 1})
    pkgs_off = discover_packages(work)
    coverage_union.persist_partial_legs(work, pr_run, (ubu_leg,))
    capsys.readouterr()
    assert coverage_union.combine_union(work, pkgs_off) == pkgs_off
    out_on_to_off = capsys.readouterr().out
    assert (
        "reused 2 item row(s) from main's record since the leg did not run"
        in out_on_to_off
    )
    from livery.extensions.coverage._parts import read_union

    unioned_1 = read_union(work)
    assert unioned_1 is not None
    assert unioned_1.files[src_rel].entry.executed == {1, 2}

    # 3. ABSENT leg transition `"off" -> "on"`: `main` on `macos-latest` holds suite
    #    row `packages/site` covering line 2, while PR switches `packages/site` to
    #    `selection = "on"` (`test_a.py`, `test_b.py` on `ubuntu` covering line 1).
    #    `combine_union` carries `packages/site`'s suite row once!
    mac_suite_part = coverage_format.Part(
        unit="packages/site",
        measurer=coverage_format.Measurer("coverage.py"),
        files={
            src_rel: coverage_format.Entry(
                digest=src_digest,
                statements=frozenset({1, 2}),
                counts={2: 1},
            )
        },
    )
    mac_suite_u = coverage_leg._stored_unit(
        [mac_suite_part], "packages/site", "cs" * 32, "401", sha
    )
    assert (
        coverage_record.put_record(
            work,
            main_push,
            leg=mac_leg,
            fresh={"packages/site": mac_suite_u},
            remove=(
                coverage_record.row_name(item_a),
                coverage_record.row_name(item_b),
            ),
            base="main",
        )
        == ""
    )
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n\n'
        '[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    from livery.workshop import _queries

    real_answer = _queries.answer
    monkeypatch.setattr("livery.extensions.coverage._parts.native", lambda _p: False)
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda target, query: (
            {"test.pytest": lambda _u: (item_a, item_b)}
            if query.name == "ci.test-items"
            else real_answer(target, query)
        ),
    )
    ubu_ia = coverage_leg._stored_unit(
        [
            coverage_format.Part(
                unit=item_a,
                measurer=coverage_format.Measurer("coverage.py"),
                files={
                    src_rel: coverage_format.Entry(
                        digest=src_digest,
                        statements=frozenset({1, 2}),
                        counts={1: 1},
                    )
                },
            )
        ],
        item_a,
        "ia" * 32,
        "402",
        sha,
    )
    ubu_ib = coverage_leg._stored_unit(
        [
            coverage_format.Part(
                unit=item_b,
                measurer=coverage_format.Measurer("coverage.py"),
                files={
                    src_rel: coverage_format.Entry(
                        digest=src_digest,
                        statements=frozenset({1, 2}),
                        counts={1: 1},
                    )
                },
            )
        ],
        item_b,
        "ib" * 32,
        "402",
        sha,
    )
    (leg_dir / coverage_record.RUN_FILE).write_text(
        json.dumps(
            {
                "schema": 1,
                "leg": ubu_leg,
                "scope": "full",
                "packages": [],
                "run": "402",
                "forge": "github",
                "units": {
                    item_a: coverage_record.unit_fields(ubu_ia),
                    item_b: coverage_record.unit_fields(ubu_ib),
                },
                "facts": coverage_record.units_facts([ubu_ia, ubu_ib]),
            }
        ),
        encoding="utf-8",
    )
    pr_run_2 = RunContext(
        "github",
        "402",
        "pull_request",
        "refs/pull/8/merge",
        sha,
        base_ref="main",
        head_ref="feat/off-to-on",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda *_a: pr_run_2)
    write_plan_meta(work, "402", {ubu_leg: 1})
    pkgs_on = discover_packages(work)
    capsys.readouterr()
    assert coverage_union.combine_union(work, pkgs_on) == pkgs_on
    out_off_to_on = capsys.readouterr().out
    assert out_off_to_on.count("reused suite row from run 401") == 1
    unioned_2 = read_union(work)
    assert unioned_2 is not None
    assert unioned_2.files[src_rel].entry.executed == {1, 2}
