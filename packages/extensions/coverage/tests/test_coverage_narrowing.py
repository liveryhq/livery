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
    mac_leg = "check-macos-latest-3.14"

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
    assert "coverage record (partial): feat/x/check-macos-latest-3.14: saved 1" in out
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
    coverage_union.persist_partial_legs(work, pr_run, ("check-ubuntu-latest-3.14",))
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
    mac_leg = "check-macos-latest-3.14"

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
    monkeypatch.setattr("livery.extensions.coverage._parts.native", lambda _p: False)
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda _r, _q: {"test.pytest": lambda _u: (item_a, item_b)},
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
    leg = "check-macos-latest-3.14"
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
