"""Tests for proved-tree early-out, batched read-set lookup, and batched ref drops."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery import git
from livery.workshop import _ci_tasks, _fold, _legs, _proved, _shard
from livery.workshop._ci_context import RunContext, state_store


def _init_repo_with_remote(tmp_path: Path) -> tuple[Path, git.StateStore]:
    """Create a minimal workspace repository with a local bare ``origin`` remote."""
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
        "extensions = []\n"
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest"]\n'
        'python-versions = ["3.14"]\n'
        "shards = { ubuntu-latest = 2, macos-latest = 2 }\n",
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    pkg = work / "packages" / "alpha"
    (pkg / "tests").mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "demo-alpha"\nextensions = []\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    (pkg / "tests" / "test_one.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


def test_lookup_proved_item_rows_reads_blobs_without_per_file_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """lookup_proved_item_rows decodes blobs from Series.rows, never Series.file."""
    work, store = _init_repo_with_remote(tmp_path)
    plat = _proved.Platform(os="ubuntu-latest", image="", python="3.14.6")
    rs = _proved.ItemReadSet(files={"packages/alpha/tests/test_one.py": "abc"})
    obs = [
        _proved.Observation(
            step="test.pytest",
            target=f"packages/alpha/tests/test_{i}.py",
            verdict=_proved.GREEN,
            fingerprint=rs.fingerprint(),
            platform=plat,
            run="101",
            sha=git.head_sha(work),
            branch="main",
            read_set=rs,
        )
        for i in range(5)
    ]
    assert (
        _proved.write_observations(
            work,
            obs,
            base=_proved.MAIN,
            leg="check-ubuntu-latest-3-14",
            store=store,
        )
        == ""
    )

    def _forbid_file(*_args: Any, **_kwargs: Any) -> tuple[str | None, str]:
        raise AssertionError("Series.file must not be called per read-set blob")

    monkeypatch.setattr(git.Series, "file", _forbid_file)
    run = RunContext(
        forge="github",
        run_id="102",
        event="push",
        ref="refs/heads/main",
        head_ref="",
        head_sha=git.head_sha(work),
        leg="check-ubuntu-latest-3.14",
    )
    targets = frozenset(
        f"test.pytest@packages/alpha/tests/test_{i}.py" for i in range(5)
    )
    grouped, why = _proved.lookup_proved_item_rows(
        work, targets, run=run, platform=plat, store=store
    )
    assert why == ""
    assert len(grouped) == 5
    for unit in targets:
        _row, decoded = grouped[unit][0]
        assert rs.fingerprint() in decoded
        assert decoded[rs.fingerprint()].files == rs.files


def test_proved_tree_stamp_promote_and_plan_legs_early_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main push with an already-proved git tree promotes records and skips checks."""
    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)
    assert len(tree_id) == 40

    branch = "feat-123-fast-tree"
    legs = ("check-ubuntu-latest-3.14", "check-macos-latest-3.14")

    # Seed main with an older coverage row (different closure) so promotion keeps it.
    old_row_name = "packages-alpha.json"
    for leg in legs:
        main_parts = _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg)
        assert (
            main_parts.put(
                store,
                {old_row_name: {"path": "packages/alpha", "closure": "oldclosure111"}},
                blobs={"blobs/facts/oldfact.json": '{"a":1}'},
                message="seed main coverage",
            )
            == ""
        )
        branch_parts = _proved.PROVED_PARTS.series("coverage", branch, leg)
        assert (
            branch_parts.put(
                store,
                {old_row_name: {"path": "packages/alpha", "closure": "newclosure222"}},
                blobs={"blobs/facts/newfact.json": '{"b":2}'},
                message="seed branch coverage",
            )
            == ""
        )
        plat = _proved.Platform(
            os=leg.split("-")[1] + "-latest", image="", python="3.14.6"
        )
        rs = _proved.ItemReadSet(files={"packages/alpha/tests/test_one.py": "hash1"})
        assert (
            _proved.write_observations(
                work,
                [
                    _proved.Observation(
                        step="test.pytest",
                        target="packages/alpha/tests/test_one.py",
                        verdict=_proved.GREEN,
                        fingerprint=rs.fingerprint(),
                        platform=plat,
                        run="500",
                        sha=sha,
                        branch=branch,
                        read_set=rs,
                    )
                ],
                base=branch,
                leg=git.slug(leg),
                store=store,
            )
            == ""
        )

    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch=branch,
            run_id="500",
            sha=sha,
            legs=legs,
            store=store,
        )
        == ""
    )
    stamped, why = _proved.read_proved_tree(work, tree_id, store=store)
    assert why == ""
    assert stamped is not None
    assert stamped.branch == branch
    assert stamped.legs == tuple(sorted(legs))

    # Push to main hits the proved-tree early-out.
    main_run = RunContext(
        forge="github",
        run_id="501",
        event="push",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )
    gh_output = tmp_path / "gh_output.txt"
    matrix, planned = _legs.plan_legs(work, run=main_run, output=gh_output, store=store)
    assert planned == {}
    # Matrix is a valid non-empty placeholder so GitHub accepts strategy.matrix.
    assert matrix["include"]
    lines = gh_output.read_text("utf-8").strip().splitlines()
    assert "skip_check=true" in lines

    # Plan ref carries verified-tree metadata.
    verified, plan_why = _shard.read_verified_plan(work, "501", store=store)
    assert plan_why == ""
    assert verified == _shard.VerifiedPlan(tree=tree_id, branch=branch, run="500")

    # Branch proved rows and coverage parts were promoted to main (with kept old row).
    for leg in legs:
        main_proved = _proved.FAMILY.series(_proved.MAIN, git.slug(leg)).rows(store)
        assert not main_proved.failed
        assert any(
            r.data.get("target") == "packages/alpha/tests/test_one.py"
            for r in main_proved.rows
        )

        promoted_parts = git.read(
            store, _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg).ref
        )
        assert promoted_parts.files is not None
        assert "blobs/facts/oldfact.json" in promoted_parts.files
        assert "blobs/facts/newfact.json" in promoted_parts.files
        current_data = json.loads(promoted_parts.files[old_row_name])
        assert current_data["closure"] == "newclosure222"
        assert any(
            name.endswith(f".oldclosure111.{old_row_name}")
            for name in promoted_parts.files
        )

    # ci.fold early-outs cleanly on this verified main run.
    _fold.fold_run(work, main_run)

    # workflow_dispatch on main never early-outs.
    dispatch_out = tmp_path / "dispatch_output.txt"
    dispatch_run = RunContext(
        forge="github",
        run_id="502",
        event="workflow_dispatch",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )
    _dispatch_matrix, dispatch_planned = _legs.plan_legs(
        work, run=dispatch_run, output=dispatch_out, store=store
    )
    assert dispatch_planned
    assert "skip_check=false" in dispatch_out.read_text("utf-8").splitlines()


def test_plan_legs_misses_when_not_all_main_legs_proved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A narrowed PR stamp (subset of legs) does not let main skip checks."""
    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch="feat-narrow",
            run_id="600",
            sha=sha,
            legs=("check-ubuntu-latest-3.14",),
            store=store,
        )
        == ""
    )
    out = tmp_path / "out.txt"
    main_run = RunContext(
        forge="github",
        run_id="601",
        event="push",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )
    _matrix, planned = _legs.plan_legs(work, run=main_run, output=out, store=store)
    assert len(planned) == 2
    assert "skip_check=false" in out.read_text("utf-8").splitlines()


def test_verdict_flow_accepts_skipped_check_on_verified_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """verdict_flow passes when check is skipped under a verified plan."""
    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)
    assert (
        _shard.write_shard_plan(
            work,
            "701",
            {},
            store=store,
            verified_tree=tree_id,
            verified_branch="feat-ok",
            verified_run="700",
        )
        == ""
    )
    run = RunContext(
        forge="github",
        run_id="701",
        event="push",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: run)

    def _fake_repo(jobs: list[Any]) -> Any:
        forge_run = SimpleNamespace(id="701", head_sha=sha)
        checks = SimpleNamespace(
            runs=lambda **_kw: [forge_run],
            jobs=lambda _rid: jobs,
        )
        return SimpleNamespace(checks=checks)

    # Green: legs succeeded, check skipped, docs succeeded.
    repo_ok = _fake_repo(
        [
            SimpleNamespace(name="legs", status="completed", conclusion="success"),
            SimpleNamespace(name="check", status="completed", conclusion="skipped"),
            SimpleNamespace(name="docs", status="completed", conclusion="success"),
            SimpleNamespace(name="gate", status="in_progress", conclusion=None),
        ]
    )
    assert (
        _ci_tasks.verdict_flow(repo_ok, needs=("check", "docs"), job="gate", root=work)
        == []
    )

    # Red if legs failed.
    repo_bad_legs = _fake_repo(
        [
            SimpleNamespace(name="legs", status="completed", conclusion="failure"),
            SimpleNamespace(name="check", status="completed", conclusion="skipped"),
            SimpleNamespace(name="docs", status="completed", conclusion="success"),
        ]
    )
    red_legs = _ci_tasks.verdict_flow(
        repo_bad_legs, needs=("check", "docs"), job="gate", root=work
    )
    assert any("legs" in line for line in red_legs)

    # Red if docs failed.
    repo_bad_docs = _fake_repo(
        [
            SimpleNamespace(name="legs", status="completed", conclusion="success"),
            SimpleNamespace(name="check", status="completed", conclusion="skipped"),
            SimpleNamespace(name="docs", status="completed", conclusion="failure"),
        ]
    )
    red_docs = _ci_tasks.verdict_flow(
        repo_bad_docs, needs=("check", "docs"), job="gate", root=work
    )
    assert any("docs" in line for line in red_docs)


def test_drop_many_batches_remote_and_local_ref_deletions(tmp_path: Path) -> None:
    """git.drop_many deletes remote refs in one push and handles missing refs."""
    _work, store = _init_repo_with_remote(tmp_path)
    refs = [f"{git.NAMESPACE}plan/batch-{i}" for i in range(4)]
    for ref in refs:
        assert git.put(store, ref, {"a.json": "{}"}, message="seed") == ""
    local_refs = [f"{git.LOCAL_NAMESPACE}tmp-{i}" for i in range(2)]
    for ref in local_refs:
        assert git.put(store, ref, {"a.json": "{}"}, message="seed local") == ""

    missing = f"{git.NAMESPACE}plan/does-not-exist"
    results = git.drop_many(store, [*refs, missing, *local_refs])
    assert all(why == "" for why in results.values())
    listed = git.list_refs(store, f"{git.NAMESPACE}plan/")
    assert listed == {}
    listed_local = git.list_refs(store, f"{git.LOCAL_NAMESPACE}tmp-")
    assert listed_local == {}


def test_sweep_proved_store_prunes_orphan_reads_and_expired_kept_parts(
    tmp_path: Path,
) -> None:
    """sweep_proved_store drops unreferenced reads/ blobs and expired kept parts."""
    from datetime import UTC, datetime, timedelta

    work, store = _init_repo_with_remote(tmp_path)
    leg = "check-ubuntu-latest-3.14"
    plat = _proved.Platform(os="ubuntu-latest", image="img-1", python="3.14.0")
    live_rs = _proved.ItemReadSet(
        files={"packages/pkg/src/pkg/mod.py": "abc"},
        dirs={},
    )
    live_digest = live_rs.fingerprint()
    obs = _proved.Observation(
        step="test.pytest",
        target="packages/pkg/tests/test_pkg.py",
        verdict="green",
        fingerprint=live_digest,
        platform=plat,
        run="800",
        sha=git.head_sha(work),
        branch="main",
        read_set=live_rs,
    )
    assert (
        _proved.write_observations(work, [obs], base=_proved.MAIN, leg=leg, store=store)
        == ""
    )
    # Plant two orphan reads/ blobs beside the live one.
    proved_ref = _proved.FAMILY.series(_proved.MAIN, leg).ref
    assert (
        git.put(
            store,
            proved_ref,
            {
                "reads/dead0001.json": '{"files":{}}',
                "reads/dead0002.json": '{"files":{}}',
            },
            message="plant orphans",
        )
        == ""
    )

    # Plant current + fresh kept + expired kept + malformed kept parts on proved-parts.
    now = datetime(2026, 12, 5, 16, 0, tzinfo=UTC)
    expired_stamp = (now - timedelta(days=2)).strftime("%Y%m%dT%H%M%SZ")
    fresh_stamp = (now - timedelta(hours=2)).strftime("%Y%m%dT%H%M%SZ")
    parts_ref = _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg).ref
    assert (
        git.put(
            store,
            parts_ref,
            {
                "blobs/facts/f1.json": "{}",
                "packages-pkg.json": json.dumps({"closure": "cur"}),
                f"{fresh_stamp}.c1.packages-pkg.json": json.dumps({"closure": "c1"}),
                f"{expired_stamp}.c0.packages-pkg.json": json.dumps({"closure": "c0"}),
                "badstamp.c0.packages-pkg.json": json.dumps({"closure": "bad"}),
                "too.many.dots.packages-pkg.json": "{}",
            },
            message="seed parts",
        )
        == ""
    )

    # Dry-run reports what would go without modifying refs.
    dry_lines = _proved.sweep_proved_store(work, dry_run=True, now=now, store=store)
    assert any("would drop 2 unreferenced read-set blob(s)" in ln for ln in dry_lines)
    assert any("would drop 3 expired kept part(s)" in ln for ln in dry_lines)

    # Live sweep prunes orphans and expired kept parts while preserving live rows/blobs.
    lines = _proved.sweep_proved_store(work, dry_run=False, now=now, store=store)
    assert any("dropped 2 unreferenced read-set blob(s)" in ln for ln in lines)
    assert any("dropped 3 expired kept part(s)" in ln for ln in lines)

    after_proved = git.read(store, proved_ref)
    assert after_proved.files is not None
    assert _proved.read_set_blob_name(live_digest) in after_proved.files
    assert "reads/dead0001.json" not in after_proved.files
    assert "reads/dead0002.json" not in after_proved.files

    after_parts = git.read(store, parts_ref)
    assert after_parts.files is not None
    assert set(after_parts.files) == {
        "blobs/facts/f1.json",
        "packages-pkg.json",
        f"{fresh_stamp}.c1.packages-pkg.json",
    }

    # Second sweep finds nothing to do.
    assert _proved.sweep_proved_store(work, dry_run=False, now=now, store=store) == []


def test_main_check_policy_defaults_and_overrides(tmp_path: Path) -> None:
    """[ci] main-check defaults to never with queue enabled, if-unproved otherwise."""
    from livery.footman import Failed
    from livery.workshop._points import main_check_policy, queue_enabled

    # Missing workshop.toml defaults to if-unproved / queue disabled.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert queue_enabled(empty) is False
    assert main_check_policy(empty) == "if-unproved"

    # Without queue: defaults to if-unproved; explicit values win.
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    assert queue_enabled(plain) is False
    assert main_check_policy(plain) == "if-unproved"
    (plain / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n[ci]\nmain-check = "always"\n'
    )
    assert main_check_policy(plain) == "always"
    (plain / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n[ci]\nmain-check = "never"\n'
    )
    assert main_check_policy(plain) == "never"

    # With queue enabled: defaults automatically to never unless explicitly set.
    queued = tmp_path / "queued"
    queued.mkdir()
    (queued / "workshop.toml").write_text('[workspace]\nextensions = ["queue"]\n')
    assert queue_enabled(queued) is True
    assert main_check_policy(queued) == "never"

    (queued / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n[ci]\nmain-check = "if-unproved"\n'
    )
    assert main_check_policy(queued) == "if-unproved"

    (queued / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n[ci]\nmain-check = "always"\n'
    )
    assert main_check_policy(queued) == "always"

    # Invalid value refuses cleanly.
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n[ci]\nmain-check = "sometimes"\n'
    )
    with pytest.raises(Failed, match="main-check"):
        main_check_policy(bad)


def test_main_check_always_runs_checks_even_on_proved_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[ci] main-check = 'always' (non-queue) never early-outs on proved trees."""
    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    (work / "workshop.toml").write_text(
        (work / "workshop.toml").read_text("utf-8") + 'main-check = "always"\n',
        encoding="utf-8",
    )
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)
    legs = ("check-ubuntu-latest-3.14", "check-macos-latest-3.14")
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch="feat-always",
            run_id="900",
            sha=sha,
            legs=legs,
            store=store,
        )
        == ""
    )
    out = tmp_path / "out.txt"
    main_run = RunContext(
        forge="github",
        run_id="901",
        event="push",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )
    _matrix, planned = _legs.plan_legs(work, run=main_run, output=out, store=store)
    assert len(planned) == 2
    assert "skip_check=false" in out.read_text("utf-8").splitlines()


def test_main_check_never_promotes_directly_in_gate_and_accepts_skipped_legs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under main-check = 'never', gate promotes records and passes without check."""
    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    # Enabling queue defaults main-check to "never" automatically.
    (work / "workshop.toml").write_text(
        (work / "workshop.toml")
        .read_text("utf-8")
        .replace("extensions = []", 'extensions = ["queue"]'),
        encoding="utf-8",
    )
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)
    branch = "feat-queue-fast"
    legs = ("check-ubuntu-latest-3.14", "check-macos-latest-3.14")

    for leg in legs:
        branch_parts = _proved.PROVED_PARTS.series("coverage", branch, leg)
        assert (
            branch_parts.put(
                store,
                {"packages-alpha.json": {"path": "packages/alpha", "closure": "c1"}},
                blobs={"blobs/facts/f1.json": '{"x":1}'},
                message="seed branch coverage",
            )
            == ""
        )
        plat = _proved.Platform(
            os=leg.split("-")[1] + "-latest", image="", python="3.14.6"
        )
        rs = _proved.ItemReadSet(files={"packages/alpha/tests/test_one.py": "h1"})
        assert (
            _proved.write_observations(
                work,
                [
                    _proved.Observation(
                        step="test.pytest",
                        target="packages/alpha/tests/test_one.py",
                        verdict=_proved.GREEN,
                        fingerprint=rs.fingerprint(),
                        platform=plat,
                        run="910",
                        sha=sha,
                        branch=branch,
                        read_set=rs,
                    )
                ],
                base=branch,
                leg=git.slug(leg),
                store=store,
            )
            == ""
        )

    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch=branch,
            run_id="910",
            sha=sha,
            legs=legs,
            store=store,
        )
        == ""
    )

    main_run = RunContext(
        forge="github",
        run_id="911",
        event="push",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )
    # Gate runs ci.fold directly (legs & check never ran): promotes proved + coverage.
    _fold.fold_run(work, main_run)
    for leg in legs:
        main_proved = _proved.FAMILY.series(_proved.MAIN, git.slug(leg)).rows(store)
        assert not main_proved.failed
        assert any(
            r.data.get("target") == "packages/alpha/tests/test_one.py"
            for r in main_proved.rows
        )
        promoted_parts = git.read(
            store, _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg).ref
        )
        assert promoted_parts.files is not None
        assert "blobs/facts/f1.json" in promoted_parts.files

    verified, plan_why = _shard.read_verified_plan(work, "911", store=store)
    assert plan_why == ""
    assert verified == _shard.VerifiedPlan(tree=tree_id, branch=branch, run="910")

    # verdict_flow accepts skipped (or absent) legs+check when docs succeeded.
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: main_run)

    def _fake_repo(jobs: list[Any]) -> Any:
        forge_run = SimpleNamespace(id="911", head_sha=sha)
        checks = SimpleNamespace(
            runs=lambda **_kw: [forge_run],
            jobs=lambda _rid: jobs,
        )
        return SimpleNamespace(checks=checks)

    repo_skipped = _fake_repo(
        [
            SimpleNamespace(name="legs", status="completed", conclusion="skipped"),
            SimpleNamespace(name="check", status="completed", conclusion="skipped"),
            SimpleNamespace(name="docs", status="completed", conclusion="success"),
            SimpleNamespace(name="gate", status="in_progress", conclusion=None),
        ]
    )
    assert (
        _ci_tasks.verdict_flow(
            repo_skipped, needs=("check", "docs"), job="gate", root=work
        )
        == []
    )

    # Absent legs & check (GitLab pipeline where check rule excluded push) also passes.
    repo_gitlab = _fake_repo(
        [
            SimpleNamespace(name="docs", status="completed", conclusion="success"),
            SimpleNamespace(name="gate", status="in_progress", conclusion=None),
        ]
    )
    assert (
        _ci_tasks.verdict_flow(
            repo_gitlab, needs=("check", "docs"), job="gate", root=work
        )
        == []
    )

    # Red if docs failed.
    repo_bad_docs = _fake_repo(
        [
            SimpleNamespace(name="legs", status="completed", conclusion="skipped"),
            SimpleNamespace(name="check", status="completed", conclusion="skipped"),
            SimpleNamespace(name="docs", status="completed", conclusion="failure"),
        ]
    )
    assert any(
        "docs" in line
        for line in _ci_tasks.verdict_flow(
            repo_bad_docs, needs=("check", "docs"), job="gate", root=work
        )
    )

    # Direct plan_legs under main-check=never emits skip_check=true.
    out = tmp_path / "never_out.txt"
    _m, planned = _legs.plan_legs(work, run=main_run, output=out, store=store)
    assert planned == {}
    assert "skip_check=true" in out.read_text("utf-8").splitlines()


def test_queue_mode_loud_narrowing_error_when_tree_unproved_on_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queue mode with explicit main-check fails loudly when narrowing did not hold."""
    from livery.footman import Failed

    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    base_toml = (
        (work / "workshop.toml")
        .read_text("utf-8")
        .replace("extensions = []", 'extensions = ["queue"]')
    )
    (work / "workshop.toml").write_text(
        base_toml + 'main-check = "if-unproved"\n', encoding="utf-8"
    )
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)
    main_run = RunContext(
        forge="github",
        run_id="920",
        event="push",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )

    # 1. Missing proved/trees record -> loud error naming commit & tree.
    pattern = (
        rf"queue mode narrowing invariant failed on main.*{sha[:12]}"
        rf".*{tree_id[:12]}.*no proved/trees record"
    )
    with pytest.raises(Failed, match=pattern):
        _legs.plan_legs(work, run=main_run, store=store)

    # 2. Unsharded repo hitting fold_run directly -> also fails loudly.
    with pytest.raises(Failed, match="queue mode narrowing invariant failed on main"):
        _fold.fold_run(work, main_run)

    # 3. Partial legs (missing macos) -> loud error naming missing leg.
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch="feat-partial",
            run_id="919",
            sha=sha,
            legs=("check-ubuntu-latest-3.14",),
            store=store,
        )
        == ""
    )
    with pytest.raises(
        Failed, match=r"missing proved leg\(s\): check-macos-latest-3\.14"
    ):
        _legs.plan_legs(work, run=main_run, store=store)

    # 4. workflow_dispatch on main never fails loudly (manual full gate).
    dispatch_out = tmp_path / "dispatch.txt"
    dispatch_run = RunContext(
        forge="github",
        run_id="921",
        event="workflow_dispatch",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )
    _dm, d_planned = _legs.plan_legs(
        work, run=dispatch_run, output=dispatch_out, store=store
    )
    assert d_planned
    assert "skip_check=false" in dispatch_out.read_text("utf-8").splitlines()

    # 5. Full proved tree under queue + main-check="if-unproved" -> narrows cleanly!
    all_legs = ("check-ubuntu-latest-3.14", "check-macos-latest-3.14")
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch="main",
            run_id="922",
            sha=sha,
            legs=all_legs,
            store=store,
        )
        == ""
    )
    ok_out = tmp_path / "ok.txt"
    _m, ok_planned = _legs.plan_legs(work, run=main_run, output=ok_out, store=store)
    assert ok_planned == {}
    assert "skip_check=true" in ok_out.read_text("utf-8").splitlines()

    # 6. Queue + explicit main-check="always": checks narrowing AND runs checks.
    (work / "workshop.toml").write_text(
        base_toml + 'main-check = "always"\n', encoding="utf-8"
    )
    always_out = tmp_path / "always.txt"
    _am, always_planned = _legs.plan_legs(
        work, run=main_run, output=always_out, store=store
    )
    assert len(always_planned) == 2
    assert "skip_check=false" in always_out.read_text("utf-8").splitlines()

    # 7. Queue + explicit main-check="always" on an UNPROVED tree -> fails loudly!
    (work / "packages" / "alpha" / "tests" / "test_one.py").write_text(
        "def test_ok() -> None:\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "feat: unproved")
    new_sha = git.head_sha(work)
    unproved_run = dataclasses.replace(main_run, run_id="923", head_sha=new_sha)
    with pytest.raises(Failed, match="queue mode narrowing invariant failed on main"):
        _legs.plan_legs(work, run=unproved_run, store=store)


def test_queue_mode_verifies_narrowing_in_gate_under_default_main_check_never(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queue mode verifies proved/trees in gate even under default main-check=never."""
    from livery.footman import Failed

    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    # Queue enabled with no explicit main-check -> inherits default "never".
    (work / "workshop.toml").write_text(
        (work / "workshop.toml")
        .read_text("utf-8")
        .replace("extensions = []", 'extensions = ["queue"]'),
        encoding="utf-8",
    )
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)
    main_run = RunContext(
        forge="github",
        run_id="930",
        event="push",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )

    # 1. Missing proved/trees record -> gate's fold_run fails loudly.
    pattern = (
        rf"queue mode narrowing invariant failed on main.*{sha[:12]}"
        rf".*{tree_id[:12]}.*no proved/trees record.*main-check = 'never'"
    )
    with pytest.raises(Failed, match=pattern):
        _fold.fold_run(work, main_run)

    # Direct plan_legs under queue + main-check=never also enforces narrowing.
    with pytest.raises(Failed, match=pattern):
        _legs.plan_legs(work, run=main_run, store=store)

    # 2. Partial proved legs -> gate's fold_run fails loudly naming the missing leg.
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch="feat-partial-never",
            run_id="929",
            sha=sha,
            legs=("check-ubuntu-latest-3.14",),
            store=store,
        )
        == ""
    )
    with pytest.raises(
        Failed, match=r"missing proved leg\(s\): check-macos-latest-3\.14"
    ):
        _fold.fold_run(work, main_run)

    # 3. workflow_dispatch on main never fails narrowing even under queue.
    dispatch_out = tmp_path / "dispatch_never.txt"
    dispatch_run = dataclasses.replace(
        main_run, run_id="931", event="workflow_dispatch"
    )
    _dm, d_planned = _legs.plan_legs(
        work, run=dispatch_run, output=dispatch_out, store=store
    )
    assert d_planned
    assert "skip_check=false" in dispatch_out.read_text("utf-8").splitlines()
    # fold_run on workflow_dispatch also skips narrowing (proceeds to shard fold).
    with pytest.raises(Failed, match="none left an artifact"):
        _fold.fold_run(work, dispatch_run, folders={})

    # 4. Once all expected legs are proved, gate's fold_run passes and promotes.
    all_legs = ("check-ubuntu-latest-3.14", "check-macos-latest-3.14")
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch="feat-full-never",
            run_id="932",
            sha=sha,
            legs=all_legs,
            store=store,
        )
        == ""
    )
    _fold.fold_run(work, main_run)
    verified, plan_why = _shard.read_verified_plan(work, "930", store=store)
    assert plan_why == ""
    assert verified == _shard.VerifiedPlan(
        tree=tree_id, branch="feat-full-never", run="932"
    )


def test_non_queue_main_check_never_does_not_fail_on_unproved_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Non-queue repos with explicit main-check=never skip narrowing verification."""
    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    (work / "workshop.toml").write_text(
        (work / "workshop.toml").read_text("utf-8") + 'main-check = "never"\n',
        encoding="utf-8",
    )
    sha = git.head_sha(work)
    main_run = RunContext(
        forge="github",
        run_id="940",
        event="push",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )

    # Without queue enabled, unproved tree logs not-promoted and passes cleanly.
    _fold.fold_run(work, main_run)
    assert "not promoted" in capsys.readouterr().out

    out = tmp_path / "non_queue_never.txt"
    _matrix, planned = _legs.plan_legs(work, run=main_run, output=out, store=store)
    assert planned == {}
    assert "skip_check=true" in out.read_text("utf-8").splitlines()
