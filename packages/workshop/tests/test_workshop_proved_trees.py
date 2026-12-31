"""Tests for proved-tree early-out, batched read-set lookup, and batched ref drops."""

from __future__ import annotations

import atexit
import dataclasses
import json
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery import git
from livery.workshop import _ci_tasks, _fold, _plan, _proved, _shard
from livery.workshop._ci_context import RunContext, state_store
from workshop_seeds import copy_seed

_SEED_HOME: Path | None = None


def _seed_home_dir() -> Path:
    global _SEED_HOME
    if _SEED_HOME is None:
        _SEED_HOME = Path(tempfile.mkdtemp(prefix="livery-proved-trees-seed-"))
        atexit.register(shutil.rmtree, _SEED_HOME, True)
    return _SEED_HOME


def _build_remote_repo_seed(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir()
    git.run(bare, "init", "--bare", "-b", "main")

    work = base / "work"
    work.mkdir()
    git.run(work, "init", "-b", "main")
    with (work / ".git" / "config").open("a", encoding="utf-8") as cfg:
        cfg.write(
            "[user]\n\tname = Test User\n\temail = test@example.com\n"
            "[commit]\n\tgpgsign = false\n"
        )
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
        'name = "demo-alpha"\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    (pkg / "tests" / "test_one.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")


def _init_repo_with_remote(tmp_path: Path) -> tuple[Path, git.StateStore]:
    """Create a minimal workspace repository with a local bare ``origin`` remote."""
    dest = copy_seed(
        _seed_home_dir(), "remote-repo", _build_remote_repo_seed, tmp_path / "rig"
    )
    work = dest / "work"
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
            leg="test-ubuntu-latest-3-14",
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
        leg="test-ubuntu-latest-3.14",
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
    legs = ("test-ubuntu-latest-3.14", "test-macos-latest-3.14")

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
    matrix, planned = _plan.plan_ci(work, run=main_run, output=gh_output, store=store)
    assert planned == {}
    # Matrix is a valid non-empty placeholder so GitHub accepts strategy.matrix.
    assert matrix["include"]
    lines = gh_output.read_text("utf-8").strip().splitlines()
    assert "run_test=false" in lines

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
    _dispatch_matrix, dispatch_planned = _plan.plan_ci(
        work, run=dispatch_run, output=dispatch_out, store=store
    )
    assert dispatch_planned
    assert "run_test=true" in dispatch_out.read_text("utf-8").splitlines()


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
            legs=("test-ubuntu-latest-3.14",),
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
    _matrix, planned = _plan.plan_ci(work, run=main_run, output=out, store=store)
    assert len(planned) == 2
    assert "run_test=true" in out.read_text("utf-8").splitlines()


def test_verdict_flow_accepts_skipped_check_on_verified_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """verdict_flow passes when test is skipped under a verified plan."""
    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)
    assert _shard.write_plan_meta(
        work,
        "701",
        {},
        verified_tree=tree_id,
        verified_branch="feat-ok",
        verified_run="700",
    ).is_file()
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

    # Green: plan succeeded, static & test skipped, docs succeeded.
    repo_ok = _fake_repo(
        [
            SimpleNamespace(name="plan", status="completed", conclusion="success"),
            SimpleNamespace(name="static", status="completed", conclusion="skipped"),
            SimpleNamespace(name="test", status="completed", conclusion="skipped"),
            SimpleNamespace(name="docs", status="completed", conclusion="success"),
            SimpleNamespace(name="gate", status="in_progress", conclusion=None),
        ]
    )
    assert (
        _ci_tasks.verdict_flow(
            repo_ok, needs=("plan", "static", "test", "docs"), job="gate", root=work
        )
        == []
    )

    # Red if plan failed.
    repo_bad_legs = _fake_repo(
        [
            SimpleNamespace(name="plan", status="completed", conclusion="failure"),
            SimpleNamespace(name="static", status="completed", conclusion="skipped"),
            SimpleNamespace(name="test", status="completed", conclusion="skipped"),
            SimpleNamespace(name="docs", status="completed", conclusion="success"),
        ]
    )
    red_legs = _ci_tasks.verdict_flow(
        repo_bad_legs, needs=("plan", "static", "test", "docs"), job="gate", root=work
    )
    assert any("plan" in line for line in red_legs)

    # Red if docs failed.
    repo_bad_docs = _fake_repo(
        [
            SimpleNamespace(name="plan", status="completed", conclusion="success"),
            SimpleNamespace(name="static", status="completed", conclusion="skipped"),
            SimpleNamespace(name="test", status="completed", conclusion="skipped"),
            SimpleNamespace(name="docs", status="completed", conclusion="failure"),
        ]
    )
    red_docs = _ci_tasks.verdict_flow(
        repo_bad_docs, needs=("plan", "static", "test", "docs"), job="gate", root=work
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
    leg = "test-ubuntu-latest-3.14"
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

    after_proved = git.read_bytes(store, proved_ref)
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


def test_sweep_proved_store_prunes_deleted_local_test_items(tmp_path: Path) -> None:
    """Local sweep drops deleted .py item rows and their orphaned read-set blobs."""
    work, store = _init_repo_with_remote(tmp_path)
    (work / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    live_test = work / "packages" / "pkg" / "tests" / "test_live.py"
    live_test.parent.mkdir(parents=True)
    live_test.write_text("def test_ok() -> None:\n    assert True\n")

    plat = _proved.Platform(os="darwin", image="local", python="3.14.0")
    sha = git.head_sha(work)
    live_rs = _proved.ItemReadSet(
        files={"packages/pkg/tests/test_live.py": "1"}, dirs={}
    )
    dead_rs = _proved.ItemReadSet(
        files={"packages/pkg/tests/test_gone.py": "2"}, dirs={}
    )
    observations = [
        _proved.Observation(
            step="test.pytest",
            target="packages/pkg/tests/test_live.py",
            verdict="green",
            fingerprint=live_rs.fingerprint(),
            platform=plat,
            run="local",
            sha=sha,
            branch="main",
            read_set=live_rs,
        ),
        _proved.Observation(
            step="test.pytest",
            target="packages/pkg/tests/test_gone.py",
            verdict="green",
            fingerprint=dead_rs.fingerprint(),
            platform=plat,
            run="local",
            sha=sha,
            branch="main",
            read_set=dead_rs,
        ),
        _proved.Observation(
            step="lint",
            target="",
            verdict="green",
            fingerprint="lint-fp",
            platform=plat,
            run="local",
            sha=sha,
            branch="main",
        ),
    ]
    assert _proved.write_observations(work, observations, local=True, store=store) == ""

    dry = _proved.sweep_proved_store(work, remote=False, dry_run=True, store=store)
    assert any("would drop 1 deleted test item row(s)" in ln for ln in dry)
    assert any("would drop 1 unreferenced read-set blob(s)" in ln for ln in dry)

    lines = _proved.sweep_proved_store(work, remote=False, dry_run=False, store=store)
    assert any("dropped 1 deleted test item row(s)" in ln for ln in lines)
    assert any("dropped 1 unreferenced read-set blob(s)" in ln for ln in lines)

    after = git.read_bytes(store, _proved.LOCAL.ref)
    assert after.files is not None
    assert _proved.read_set_blob_name(live_rs.fingerprint()) in after.files
    assert _proved.read_set_blob_name(dead_rs.fingerprint()) not in after.files
    rows = _proved.LOCAL.rows(
        store, only=lambda n: not n.startswith(_proved.READS_PREFIX)
    )
    units = {_proved.UnitRow.from_dict(r.data).unit for r in rows.rows}
    assert units == {"test.pytest@packages/pkg/tests/test_live.py", "lint@"}

    # A deleted .py item without a read-set blob drops cleanly with no orphans.
    no_rs = _proved.Observation(
        step="test.pytest",
        target="packages/pkg/tests/test_gone_plain.py",
        verdict="green",
        fingerprint="plain-fp",
        platform=plat,
        run="local",
        sha=sha,
        branch="main",
    )
    assert _proved.write_observations(work, [no_rs], local=True, store=store) == ""
    lines2 = _proved.sweep_proved_store(work, remote=False, dry_run=False, store=store)
    assert any("dropped 1 deleted test item row(s)" in ln for ln in lines2)
    assert not any("unreferenced read-set" in ln for ln in lines2)
    assert (
        _proved.sweep_proved_store(work, remote=False, dry_run=False, store=store) == []
    )


def test_main_check_policy_defaults_and_overrides(tmp_path: Path) -> None:
    """[ci] main-check defaults to never with queue enabled, if-unproved otherwise."""
    from livery.footman import Failed
    from livery.workshop._triggers import main_check_policy, queue_enabled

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
    with pytest.raises(Failed, match="queue"):
        main_check_policy(plain)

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
    legs = ("test-ubuntu-latest-3.14", "test-macos-latest-3.14")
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
    _matrix, planned = _plan.plan_ci(work, run=main_run, output=out, store=store)
    assert len(planned) == 2
    assert "run_test=true" in out.read_text("utf-8").splitlines()


def test_main_check_never_promotes_directly_in_gate_and_accepts_skipped_legs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under main-check = 'never', gate promotes records and passes without check."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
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
    legs = ("test-ubuntu-latest-3.14", "test-macos-latest-3.14")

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
            SimpleNamespace(name="plan", status="completed", conclusion="skipped"),
            SimpleNamespace(name="static", status="completed", conclusion="skipped"),
            SimpleNamespace(name="test", status="completed", conclusion="skipped"),
            SimpleNamespace(name="docs", status="completed", conclusion="success"),
            SimpleNamespace(name="gate", status="in_progress", conclusion=None),
        ]
    )
    assert (
        _ci_tasks.verdict_flow(
            repo_skipped,
            needs=("plan", "static", "test", "docs"),
            job="gate",
            root=work,
        )
        == []
    )

    # Absent plan/static/test (GitLab pipeline where rule excluded push) also passes.
    repo_gitlab = _fake_repo(
        [
            SimpleNamespace(name="docs", status="completed", conclusion="success"),
            SimpleNamespace(name="gate", status="in_progress", conclusion=None),
        ]
    )
    assert (
        _ci_tasks.verdict_flow(
            repo_gitlab,
            needs=("plan", "static", "test", "docs"),
            job="gate",
            root=work,
        )
        == []
    )

    # Red if docs failed.
    repo_bad_docs = _fake_repo(
        [
            SimpleNamespace(name="plan", status="completed", conclusion="skipped"),
            SimpleNamespace(name="static", status="completed", conclusion="skipped"),
            SimpleNamespace(name="test", status="completed", conclusion="skipped"),
            SimpleNamespace(name="docs", status="completed", conclusion="failure"),
        ]
    )
    assert any(
        "docs" in line
        for line in _ci_tasks.verdict_flow(
            repo_bad_docs,
            needs=("plan", "static", "test", "docs"),
            job="gate",
            root=work,
        )
    )

    # Direct plan_ci under main-check=never emits run_test=false.
    out = tmp_path / "never_out.txt"
    _m, planned = _plan.plan_ci(work, run=main_run, output=out, store=store)
    assert planned == {}
    assert "run_test=false" in out.read_text("utf-8").splitlines()


def test_queue_mode_empty_state_store_never_fails_main_check_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wiping proved/trees under queue never fails: if-unproved/always run checks."""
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

    # 1. Empty state store (e.g. birth push or wiped refs/workshop/*) under
    #    queue + main-check="if-unproved" -> falls back to running check legs.
    miss_out = tmp_path / "miss.txt"
    _mm, miss_planned = _plan.plan_ci(work, run=main_run, output=miss_out, store=store)
    assert len(miss_planned) == 2
    assert "run_test=true" in miss_out.read_text("utf-8").splitlines()

    # 2. fold_run on an unproved push under if-unproved proceeds directly to
    #    normal shard folding instead of failing on missing proved/trees.
    from livery.footman import Failed

    with pytest.raises(Failed, match="none left an artifact"):
        _fold.fold_run(work, main_run, folders={})

    # 3. Partial legs (missing macos) under queue + if-unproved -> runs checks.
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch="feat-partial",
            run_id="919",
            sha=sha,
            legs=("test-ubuntu-latest-3.14",),
            store=store,
        )
        == ""
    )
    partial_out = tmp_path / "partial.txt"
    _pm, partial_planned = _plan.plan_ci(
        work, run=main_run, output=partial_out, store=store
    )
    assert len(partial_planned) == 2
    assert "run_test=true" in partial_out.read_text("utf-8").splitlines()

    # 4. workflow_dispatch on main always runs full checks.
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
    _dm, d_planned = _plan.plan_ci(
        work, run=dispatch_run, output=dispatch_out, store=store
    )
    assert d_planned
    assert "run_test=true" in dispatch_out.read_text("utf-8").splitlines()

    # 5. Full proved tree under queue + main-check="if-unproved" -> narrows cleanly!
    all_legs = ("test-ubuntu-latest-3.14", "test-macos-latest-3.14")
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
    _m, ok_planned = _plan.plan_ci(work, run=main_run, output=ok_out, store=store)
    assert ok_planned == {}
    assert "run_test=false" in ok_out.read_text("utf-8").splitlines()

    # 6. Queue + explicit main-check="always": always runs checks (proved or unproved).
    (work / "workshop.toml").write_text(
        base_toml + 'main-check = "always"\n', encoding="utf-8"
    )
    always_out = tmp_path / "always.txt"
    _am, always_planned = _plan.plan_ci(
        work, run=main_run, output=always_out, store=store
    )
    assert len(always_planned) == 2
    assert "run_test=true" in always_out.read_text("utf-8").splitlines()

    # 7. Queue + explicit main-check="always" on an unproved tree -> runs checks.
    (work / "packages" / "alpha" / "tests" / "test_one.py").write_text(
        "def test_ok() -> None:\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "feat: unproved")
    new_sha = git.head_sha(work)
    unproved_run = dataclasses.replace(main_run, run_id="923", head_sha=new_sha)
    unproved_out = tmp_path / "always_unproved.txt"
    _um, unproved_planned = _plan.plan_ci(
        work, run=unproved_run, output=unproved_out, store=store
    )
    assert len(unproved_planned) == 2
    assert "run_test=true" in unproved_out.read_text("utf-8").splitlines()


def test_queue_mode_main_check_never_tolerates_wiped_store_and_promotes_when_proved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under default queue main-check=never, missing/partial proofs warn and pass."""
    from livery.footman import Failed

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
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

    # 1. Missing proved/trees record (e.g. wiped state store) -> logs not promoted
    #    and passes cleanly without writing a bogus verified plan.
    _fold.fold_run(work, main_run)
    out = capsys.readouterr().out
    assert f"tree {tree_id[:12]} not promoted (no proved/trees record)" in out
    verified_miss, _miss_why = _shard.read_verified_plan(work, "930", store=store)
    assert verified_miss is None

    # Direct plan_ci under queue + main-check=never also skips cleanly.
    never_out = tmp_path / "never_miss.txt"
    _nm, never_planned = _plan.plan_ci(
        work, run=main_run, output=never_out, store=store
    )
    assert never_planned == {}
    assert "run_test=false" in never_out.read_text("utf-8").splitlines()
    capsys.readouterr()

    # 2. Partial proved legs -> logs missing leg, does not promote, does not fail.
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch="feat-partial-never",
            run_id="929",
            sha=sha,
            legs=("test-ubuntu-latest-3.14",),
            store=store,
        )
        == ""
    )
    _fold.fold_run(work, main_run)
    partial_out = capsys.readouterr().out
    assert "missing proved leg(s): test-macos-latest-3.14" in partial_out
    verified_partial, _partial_why = _shard.read_verified_plan(work, "930", store=store)
    assert verified_partial is None

    # 3. workflow_dispatch on main runs full checks and proceeds to shard fold.
    dispatch_out = tmp_path / "dispatch_never.txt"
    dispatch_run = dataclasses.replace(
        main_run, run_id="931", event="workflow_dispatch"
    )
    _dm, d_planned = _plan.plan_ci(
        work, run=dispatch_run, output=dispatch_out, store=store
    )
    assert d_planned
    assert "run_test=true" in dispatch_out.read_text("utf-8").splitlines()
    with pytest.raises(Failed, match="none left an artifact"):
        _fold.fold_run(work, dispatch_run, folders={})

    # 4. Once all expected legs are proved, gate's fold_run passes and promotes.
    all_legs = ("test-ubuntu-latest-3.14", "test-macos-latest-3.14")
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
    """Non-queue repos refuse [ci] main-check = 'never' outright."""
    from livery.footman import Failed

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

    with pytest.raises(Failed, match="queue"):
        _fold.fold_run(work, main_run)

    out = tmp_path / "non_queue_never.txt"
    with pytest.raises(Failed, match="queue"):
        _plan.plan_ci(work, run=main_run, output=out, store=store)


def test_batch_member_without_proved_batch_tree_skips_promotion_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An invalid batch-member tree never promotes or records verified, nor fails CI."""
    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    (work / "workshop.toml").write_text(
        (work / "workshop.toml")
        .read_text("utf-8")
        .replace("extensions = []", 'extensions = ["queue"]'),
        encoding="utf-8",
    )
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)
    all_legs = ("test-ubuntu-latest-3.14", "test-macos-latest-3.14")
    main_run = RunContext(
        forge="github",
        run_id="950",
        event="push",
        ref="refs/heads/main",
        head_ref="",
        head_sha=sha,
        leg="",
    )
    missing_tip = "b" * 40

    # 1. batch-member row with empty batch_tree -> not promoted, no verified plan.
    empty_ref = _proved.ProvedTree(
        tree=tree_id,
        branch="livery-queue-batch-empty",
        run="948",
        sha=sha,
        legs=all_legs,
        kind="batch-member",
        batch_tree="",
    )
    assert (
        _proved.TREES.put(
            store,
            {_proved.tree_row_name(tree_id): empty_ref.to_dict()},
            message="seed batch-member without batch_tree",
        )
        == ""
    )
    _fold.fold_run(work, main_run)
    assert "batch-member tree has no batch_tree reference" in capsys.readouterr().out
    verified_empty, _ = _shard.read_verified_plan(work, "950", store=store)
    assert verified_empty is None
    _plan.plan_ci(work, run=main_run, store=store)
    assert "batch-member tree has no batch_tree reference" in capsys.readouterr().out

    # 2. batch-member pointing to a batch_tree absent from proved/trees -> not promoted.
    dangling = _proved.ProvedTree(
        tree=tree_id,
        branch="livery-queue-batch-dangling",
        run="949",
        sha=sha,
        legs=all_legs,
        kind="batch-member",
        batch_tree=missing_tip,
    )
    assert (
        _proved.TREES.put(
            store,
            {_proved.tree_row_name(tree_id): dangling.to_dict()},
            message="seed dangling batch-member",
        )
        == ""
    )
    _fold.fold_run(work, main_run)
    assert f"referenced batch_tree {missing_tip[:12]} is missing" in (
        capsys.readouterr().out
    )

    # 3. Direct promote_proved_tree_to_main refuses batch-member trees outright.
    promoted, promo_why = _proved.promote_proved_tree_to_main(
        work,
        dangling,
        expected_legs=all_legs,
        store=store,
    )
    assert promoted is False
    assert "batch-member" in promo_why

    # 4. Referenced batch_tree exists, but is batch-member (not direct) -> not promoted.
    chained = _proved.ProvedTree(
        tree=missing_tip,
        branch="livery-queue-batch-dangling",
        run="949",
        sha=sha,
        legs=all_legs,
        kind="batch-member",
        batch_tree="c" * 40,
    )
    assert (
        _proved.TREES.put(
            store,
            {_proved.tree_row_name(missing_tip): chained.to_dict()},
            message="seed non-direct batch_tree",
        )
        == ""
    )
    _fold.fold_run(work, main_run)
    assert "expected 'direct'" in capsys.readouterr().out

    # 5. Referenced batch_tree is direct, missing a required leg -> not promoted.
    partial_tip = _proved.ProvedTree(
        tree=missing_tip,
        branch="livery-queue-batch-dangling",
        run="949",
        sha=sha,
        legs=("test-ubuntu-latest-3.14",),
        kind="direct",
    )
    assert (
        _proved.TREES.put(
            store,
            {_proved.tree_row_name(missing_tip): partial_tip.to_dict()},
            message="seed partial direct batch_tree",
        )
        == ""
    )
    _fold.fold_run(work, main_run)
    assert "missing proved leg(s): test-macos-latest-3.14" in capsys.readouterr().out
    verified_partial, _ = _shard.read_verified_plan(work, "950", store=store)
    assert verified_partial is None


def test_batch_member_main_push_skips_check_without_premature_promotion_and_tip_promotes(  # noqa: E501
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Batch-member skips check without promotion; tip promotes on main."""
    from livery.workshop import BatchProvenance, _triggers, write_batch_provenance

    work, store = _init_repo_with_remote(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _root: store)
    (work / "workshop.toml").write_text(
        (work / "workshop.toml")
        .read_text("utf-8")
        .replace("extensions = []", 'extensions = ["queue"]')
        + 'main-check = "if-unproved"\n',
        encoding="utf-8",
    )
    git.run(work, "add", "workshop.toml")
    git.run(work, "commit", "-m", "enable queue")
    git.run(work, "push", "origin", "main")
    t0_tree = _proved.head_tree_id(work)
    t0_sha = git.head_sha(work)

    # Commit M1 (intermediate batch member tree T1).
    (work / "packages" / "alpha" / "tests" / "test_one.py").write_text(
        "def test_ok() -> None:\n    assert 1 == 1\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "feat: member 1")
    m1_sha = git.head_sha(work)
    t1_tree = _proved.head_tree_id(work)

    # Commit M2 (batch tip tree T2), pushed so origin/main supersedes M1.
    (work / "packages" / "alpha" / "tests" / "test_one.py").write_text(
        "def test_ok() -> None:\n    assert 2 == 2\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "feat: member 2")
    m2_sha = git.head_sha(work)
    t2_tree = _proved.head_tree_id(work)
    git.run(work, "push", "origin", "main")

    all_legs = ("test-ubuntu-latest-3.14", "test-macos-latest-3.14")
    batch_branch = "livery-queue/batch-tip01"
    batch_slug = git.slug(batch_branch)

    # T0 was already directly proved -> stamp_batch_proved_trees must NOT downgrade it!
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=t0_tree,
            branch="feat-existing",
            run_id="999",
            sha=t0_sha,
            legs=all_legs,
            store=store,
        )
        == ""
    )

    # Seed proved rows & proved-parts on the batch branch.
    for leg in all_legs:
        parts = _proved.PROVED_PARTS.series("coverage", batch_slug, leg)
        assert (
            parts.put(
                store,
                {
                    "packages-alpha.json": {
                        "path": "packages/alpha",
                        "closure": "batchtip222",
                    }
                },
                blobs={"blobs/facts/batchfact.json": '{"batch":1}'},
                message="seed batch coverage",
            )
            == ""
        )
        plat = _proved.Platform(
            os=leg.split("-")[1] + "-latest", image="", python="3.14.6"
        )
        rs = _proved.ItemReadSet(
            files={"packages/alpha/tests/test_one.py": "batchhash"}
        )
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
                        run="1000",
                        sha=m2_sha,
                        branch=batch_branch,
                        read_set=rs,
                    )
                ],
                base=batch_slug,
                leg=git.slug(leg),
                store=store,
            )
            == ""
        )

    # Write BatchProvenance and stamp T2 (direct) + T1 (batch-member).
    assert (
        write_batch_provenance(
            work,
            BatchProvenance(
                batch_id="tip01",
                branch=batch_branch,
                base_sha=t0_sha,
                members=(1, 2),
                member_bases=("feat/m1", "feat/m2"),
                expected_trees=(t0_tree, t1_tree, t2_tree),
            ),
            store=store,
        )
        == ""
    )
    batch_run = RunContext(
        forge="github",
        run_id="1000",
        event="push",
        ref=f"refs/heads/{batch_branch}",
        head_sha=m2_sha,
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: batch_run)
    green_jobs = (
        SimpleNamespace(
            name="test (ubuntu-latest, 3.14)", status="completed", conclusion="success"
        ),
        SimpleNamespace(
            name="test (macos-latest, 3.14)", status="completed", conclusion="success"
        ),
    )
    _ci_tasks._stamp_green_tree(work, green_jobs)  # type: ignore[arg-type]

    # Verify proved/trees stamps: T2 direct, T1 batch-member -> T2, T0 still direct.
    st_t2, why_t2 = _proved.read_proved_tree(work, t2_tree, store=store)
    assert why_t2 == "" and st_t2 is not None
    assert st_t2.kind == "direct"
    assert st_t2.batch_tree == ""

    st_t1, why_t1 = _proved.read_proved_tree(work, t1_tree, store=store)
    assert why_t1 == "" and st_t1 is not None
    assert st_t1.kind == "batch-member"
    assert st_t1.batch_tree == t2_tree

    st_t0, why_t0 = _proved.read_proved_tree(work, t0_tree, store=store)
    assert why_t0 == "" and st_t0 is not None
    assert st_t0.kind == "direct"
    assert st_t0.branch == "feat-existing"

    # --- 1. Check out intermediate commit M1 (T1, superseded on origin/main by M2) ---
    git.run(work, "checkout", "--quiet", m1_sha)
    assert _proved.is_superseded_on_main(work, m1_sha) is True

    m1_run = RunContext(
        forge="github",
        run_id="1001",
        event="push",
        ref="refs/heads/main",
        head_sha=m1_sha,
    )
    m1_out = tmp_path / "m1_out.txt"
    _matrix1, planned1 = _plan.plan_ci(work, run=m1_run, output=m1_out, store=store)
    assert planned1 == {}
    m1_lines = m1_out.read_text("utf-8").splitlines()
    assert "run_test=false" in m1_lines
    assert "run_docs=false" in m1_lines

    verified1, vp_why1 = _shard.read_verified_plan(work, "1001", store=store)
    assert vp_why1 == ""
    assert verified1 == _shard.VerifiedPlan(
        tree=t1_tree,
        branch=batch_slug,
        run="1000",
        kind="batch-member",
        superseded=True,
        skip_docs=True,
    )

    # NO premature promotion to main!
    for leg in all_legs:
        main_proved = _proved.FAMILY.series(_proved.MAIN, git.slug(leg)).rows(store)
        assert not main_proved.failed
        assert main_proved.rows == ()
        main_parts = git.read(
            store, _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg).ref
        )
        assert main_parts.files is None

    # ci.fold early-outs cleanly without promoting.
    _fold.fold_run(work, m1_run)

    # verdict_flow accepts skipped check AND skipped docs on superseded batch-member.
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: m1_run)
    forge_run_m1 = SimpleNamespace(id="1001", head_sha=m1_sha)
    repo_m1: Any = SimpleNamespace(
        checks=SimpleNamespace(
            runs=lambda **_kw: [forge_run_m1],
            jobs=lambda _rid: [
                SimpleNamespace(name="plan", status="completed", conclusion="success"),
                SimpleNamespace(
                    name="static", status="completed", conclusion="skipped"
                ),
                SimpleNamespace(name="test", status="completed", conclusion="skipped"),
                SimpleNamespace(name="docs", status="completed", conclusion="skipped"),
                SimpleNamespace(name="gate", status="in_progress", conclusion=None),
            ],
        )
    )
    assert (
        _ci_tasks.verdict_flow(
            repo_m1,
            needs=("plan", "static", "test", "docs"),
            job="gate",
            root=work,
        )
        == []
    )

    # run_trigger fast-exits merge/docs and skips merge-only gate tasks.
    monkeypatch.setattr(_triggers, "run_context", lambda: m1_run)
    monkeypatch.setattr(_triggers, "state_store", lambda _root: store)
    monkeypatch.setattr(
        _triggers, "_CONTRIBUTED_JOBS", dict(_triggers._CONTRIBUTED_JOBS)
    )
    _triggers.contribute_job(
        "pull-request",
        _triggers.Job("docs"),
        entries=(_triggers.Entry("pull-request", "docs", "docs.build"),),
        gates=True,
        extension="docs",
    )
    spawned: list[list[str]] = []

    def _record_docs(argv: list[str], _env: dict[str, str]) -> int:
        spawned.append(argv)
        return 0

    _triggers.run_trigger(work, "pull-request", "docs", spawn=_record_docs)
    assert spawned == []

    gate_spawned: list[list[str]] = []

    def _record_gate(argv: list[str], _env: dict[str, str]) -> int:
        gate_spawned.append(argv)
        return 0

    _triggers.run_trigger(work, "pull-request", "gate", spawn=_record_gate)
    gate_tasks = [argv[-1] if len(argv) == 2 else argv[1] for argv in gate_spawned]
    assert "janitor" not in gate_tasks
    assert any("ci.fold" in " ".join(argv) for argv in gate_spawned)
    _ = capsys.readouterr()

    # --- 2. Check out batch tip M2 (T2, current tip of origin/main) ---
    git.run(work, "checkout", "--quiet", "main")
    assert _proved.is_superseded_on_main(work, m2_sha) is False

    m2_run = RunContext(
        forge="github",
        run_id="1002",
        event="push",
        ref="refs/heads/main",
        head_sha=m2_sha,
    )
    m2_out = tmp_path / "m2_out.txt"
    _matrix2, planned2 = _plan.plan_ci(work, run=m2_run, output=m2_out, store=store)
    assert planned2 == {}
    m2_lines = m2_out.read_text("utf-8").splitlines()
    assert "run_test=false" in m2_lines
    assert "run_docs=false" in m2_lines

    # Tip M2 promoted batch proved rows AND coverage proved-parts to main!
    for leg in all_legs:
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
        assert "blobs/facts/batchfact.json" in promoted_parts.files


def test_promote_batch_tree_carries_forward_member_extra_bases_rows_and_parts(
    tmp_path: Path,
) -> None:
    """Promoting a queue batch tree carries forward member rows and parts."""
    work, store = _init_repo_with_remote(tmp_path)
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)

    leg = "test-ubuntu-latest-3.14"
    leg_slug = git.slug(leg)
    plat = _proved.Platform(os="ubuntu-latest", image="", python="3.14.6")

    member_branch = "feat/pr-a"
    member_slug = git.slug(member_branch)
    batch_branch = "livery-queue/batch-abc123"
    batch_slug = git.slug(batch_branch)

    # Seed member PR branch with item-a (skipped on batch) + older item-both,
    # plus coverage proved-parts for packages/alpha and packages/shared.
    rs_a = _proved.ItemReadSet(files={"packages/alpha/tests/test_a.py": "hash-a"})
    rs_both_old = _proved.ItemReadSet(
        files={"packages/alpha/tests/test_both.py": "hash-both-old"}
    )
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="packages/alpha/tests/test_a.py::test_item_a",
                    verdict=_proved.GREEN,
                    fingerprint=rs_a.fingerprint(),
                    platform=plat,
                    run="100",
                    sha=sha,
                    branch=member_branch,
                    when="2026-12-09T10:00:00+00:00",
                    read_set=rs_a,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target="packages/alpha/tests/test_both.py::test_item_both",
                    verdict=_proved.GREEN,
                    fingerprint=rs_both_old.fingerprint(),
                    platform=plat,
                    run="100",
                    sha=sha,
                    branch=member_branch,
                    when="2026-12-09T10:00:00+00:00",
                    read_set=rs_both_old,
                ),
            ],
            base=member_slug,
            leg=leg_slug,
            store=store,
        )
        == ""
    )
    assert (
        _proved.PROVED_PARTS.series("coverage", member_slug, leg).put(
            store,
            {
                "packages-alpha.json": {
                    "path": "packages/alpha",
                    "closure": "closure-pr-a",
                },
                "packages-shared.json": {
                    "path": "packages/shared",
                    "closure": "closure-shared-old",
                },
            },
            blobs={"blobs/facts/fact-pr-a.json": '{"from":"pr-a"}'},
            message="seed member PR coverage",
        )
        == ""
    )

    # Seed batch branch with item-b + newer item-both (skipping item-a),
    # plus coverage proved-parts for packages/beta and newer packages/shared.
    rs_b = _proved.ItemReadSet(files={"packages/beta/tests/test_b.py": "hash-b"})
    rs_both_new = _proved.ItemReadSet(
        files={"packages/alpha/tests/test_both.py": "hash-both-new"}
    )
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="packages/beta/tests/test_b.py::test_item_b",
                    verdict=_proved.GREEN,
                    fingerprint=rs_b.fingerprint(),
                    platform=plat,
                    run="200",
                    sha=sha,
                    branch=batch_branch,
                    when="2026-12-09T11:00:00+00:00",
                    read_set=rs_b,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target="packages/alpha/tests/test_both.py::test_item_both",
                    verdict=_proved.GREEN,
                    fingerprint=rs_both_new.fingerprint(),
                    platform=plat,
                    run="200",
                    sha=sha,
                    branch=batch_branch,
                    when="2026-12-09T11:00:00+00:00",
                    read_set=rs_both_new,
                ),
            ],
            base=batch_slug,
            leg=leg_slug,
            store=store,
        )
        == ""
    )
    assert (
        _proved.PROVED_PARTS.series("coverage", batch_slug, leg).put(
            store,
            {
                "packages-beta.json": {
                    "path": "packages/beta",
                    "closure": "closure-batch-b",
                },
                "packages-shared.json": {
                    "path": "packages/shared",
                    "closure": "closure-shared-new",
                },
            },
            blobs={"blobs/facts/fact-batch.json": '{"from":"batch"}'},
            message="seed batch coverage",
        )
        == ""
    )

    # Record BatchProvenance and stamp the batch tip tree (stores slugged branch).
    assert (
        _proved.write_batch_provenance(
            work,
            _proved.BatchProvenance(
                batch_id="abc123",
                branch=batch_branch,
                base_sha=sha,
                members=(1,),
                member_bases=(member_branch,),
            ),
            store=store,
        )
        == ""
    )
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree_id,
            branch=batch_branch,
            run_id="200",
            sha=sha,
            legs=(leg,),
            store=store,
        )
        == ""
    )
    proved_tree, read_why = _proved.read_proved_tree(work, tree_id, store=store)
    assert read_why == "" and proved_tree is not None

    ok, promo_why = _proved.promote_proved_tree_to_main(
        work, proved_tree, expected_legs=(leg,), store=store
    )
    assert ok is True, promo_why
    assert promo_why == ""

    # proved/main/<leg> has item-a (with blob), item-b (with blob), and item-both
    # led by the batch tip's newer row.
    main_ref = _proved.FAMILY.series(_proved.MAIN, leg_slug).ref
    main_raw = git.read_bytes(store, main_ref)
    assert main_raw.files is not None
    assert _proved.read_set_blob_name(rs_a.fingerprint()) in main_raw.files
    assert _proved.read_set_blob_name(rs_b.fingerprint()) in main_raw.files
    assert _proved.read_set_blob_name(rs_both_new.fingerprint()) in main_raw.files

    main_rows = _proved.FAMILY.series(_proved.MAIN, leg_slug).rows(
        store, only=lambda name: not name.startswith(_proved.READS_PREFIX)
    )
    assert not main_rows.failed
    by_target = {
        str(row.data.get("target")): _proved.UnitRow.from_dict(row.data)
        for row in main_rows.rows
    }
    assert "packages/alpha/tests/test_a.py::test_item_a" in by_target
    assert "packages/beta/tests/test_b.py::test_item_b" in by_target
    assert "packages/alpha/tests/test_both.py::test_item_both" in by_target

    both_row = by_target["packages/alpha/tests/test_both.py::test_item_both"]
    assert both_row.entries[0].run == "200"
    assert both_row.entries[0].branch == batch_branch
    assert both_row.entries[0].fingerprint == rs_both_new.fingerprint()

    # proved-parts/coverage/main/<leg> has both member PR parts and batch parts,
    # with batch tip winning on overlapping packages-shared.json.
    promoted_parts = git.read(
        store, _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg).ref
    )
    assert promoted_parts.files is not None
    assert "blobs/facts/fact-pr-a.json" in promoted_parts.files
    assert "blobs/facts/fact-batch.json" in promoted_parts.files
    assert (
        json.loads(promoted_parts.files["packages-alpha.json"])["closure"]
        == "closure-pr-a"
    )
    assert (
        json.loads(promoted_parts.files["packages-beta.json"])["closure"]
        == "closure-batch-b"
    )
    assert (
        json.loads(promoted_parts.files["packages-shared.json"])["closure"]
        == "closure-shared-new"
    )
    assert any(
        name.endswith(".closure-shared-old.packages-shared.json")
        for name in promoted_parts.files
    )


def test_promote_batch_tree_ignores_missing_or_deleted_member_refs(
    tmp_path: Path,
) -> None:
    """Missing or already-pruned member PR refs do not block batch promotion."""
    work, store = _init_repo_with_remote(tmp_path)
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)

    leg = "test-ubuntu-latest-3.14"
    leg_slug = git.slug(leg)
    plat = _proved.Platform(os="ubuntu-latest", image="", python="3.14.6")

    batch_branch = "livery-queue/batch-missing1"
    batch_slug = git.slug(batch_branch)

    # Seed ONLY the batch branch; member branches in provenance have no refs at all.
    rs_b = _proved.ItemReadSet(files={"packages/beta/tests/test_b.py": "hash-only-b"})
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="test.pytest",
                    target="packages/beta/tests/test_b.py::test_only_batch",
                    verdict=_proved.GREEN,
                    fingerprint=rs_b.fingerprint(),
                    platform=plat,
                    run="300",
                    sha=sha,
                    branch=batch_branch,
                    read_set=rs_b,
                )
            ],
            base=batch_slug,
            leg=leg_slug,
            store=store,
        )
        == ""
    )
    assert (
        _proved.PROVED_PARTS.series("coverage", batch_slug, leg).put(
            store,
            {"packages-beta.json": {"path": "packages/beta", "closure": "closure-b"}},
            blobs={"blobs/facts/only-batch.json": '{"only":"batch"}'},
            message="seed batch coverage",
        )
        == ""
    )
    assert (
        _proved.write_batch_provenance(
            work,
            _proved.BatchProvenance(
                batch_id="missing1",
                branch=batch_branch,
                base_sha=sha,
                members=(10, 11),
                member_bases=("feat/already-pruned", "feat/never-existed"),
            ),
            store=store,
        )
        == ""
    )

    # Also exercise unslugged ``livery-queue/*`` branch name directly on ProvedTree.
    proved_tree = _proved.ProvedTree(
        tree=tree_id,
        branch=batch_branch,
        run="300",
        sha=sha,
        legs=(leg,),
    )
    ok, promo_why = _proved.promote_proved_tree_to_main(
        work, proved_tree, expected_legs=(leg,), store=store
    )
    assert ok is True, promo_why
    assert promo_why == ""

    main_ref = _proved.FAMILY.series(_proved.MAIN, leg_slug).ref
    main_raw = git.read_bytes(store, main_ref)
    assert main_raw.files is not None
    assert _proved.read_set_blob_name(rs_b.fingerprint()) in main_raw.files

    main_rows = _proved.FAMILY.series(_proved.MAIN, leg_slug).rows(
        store, only=lambda name: not name.startswith(_proved.READS_PREFIX)
    )
    assert not main_rows.failed
    assert any(
        r.data.get("target") == "packages/beta/tests/test_b.py::test_only_batch"
        for r in main_rows.rows
    )

    promoted_parts = git.read(
        store, _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg).ref
    )
    assert promoted_parts.files is not None
    assert "blobs/facts/only-batch.json" in promoted_parts.files
    assert (
        json.loads(promoted_parts.files["packages-beta.json"])["closure"] == "closure-b"
    )


def test_batch_promotion_refuses_missing_batch_parts_and_preserves_newer_main_rows(
    tmp_path: Path,
) -> None:
    """Batch promotion never overwrites main with stale member-PR proved-parts."""
    work, store = _init_repo_with_remote(tmp_path)
    tree_id = _proved.head_tree_id(work)
    sha = git.head_sha(work)
    leg = "check-ubuntu-latest-3-14"
    batch_branch = "livery-queue/batch-guard1"
    member_branch = "feat/stale-pr"
    member_slug = git.slug(member_branch)
    batch_slug = git.slug(batch_branch)

    # Seed main with a newer coverage row (run 500) and the member PR with
    # an older pre-release row (run 400).
    main_series = _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg)
    assert (
        main_series.put(
            store,
            {
                "packages-alpha.json": {
                    "schema": 1,
                    "closure": "closure-new-main",
                    "run": "500",
                    "files": {"a.py": {"facts": "fact-new"}},
                },
            },
            blobs={"blobs/facts/fact-new.json": '{"lines":[1]}'},
            message="seed main newer coverage",
        )
        == ""
    )
    member_series = _proved.PROVED_PARTS.series("coverage", member_slug, leg)
    assert (
        member_series.put(
            store,
            {
                "packages-alpha.json": {
                    "schema": 1,
                    "closure": "closure-stale-pr",
                    "run": "400",
                    "files": {"a.py": {"facts": "fact-old"}},
                },
                "packages-pr-only.json": {
                    "schema": 1,
                    "closure": "closure-pr-only",
                    "run": "400",
                    "files": {"p.py": {"facts": "fact-old"}},
                },
            },
            blobs={"blobs/facts/fact-old.json": '{"lines":[1]}'},
            message="seed member PR stale coverage",
        )
        == ""
    )
    assert (
        _proved.write_batch_provenance(
            work,
            _proved.BatchProvenance(
                batch_id="guard1",
                branch=batch_branch,
                base_sha=sha,
                members=(1,),
                member_bases=(member_branch,),
            ),
            store=store,
        )
        == ""
    )
    proved_tree = _proved.ProvedTree(
        tree=tree_id, branch=batch_branch, run="600", sha=sha, legs=(leg,)
    )

    # 1. Batch tip has no proved-parts/coverage yet: refuse rather than
    # regressing main backwards to the stale member-PR ref.
    ok, why = _proved.promote_proved_tree_to_main(
        work, proved_tree, expected_legs=(leg,), store=store
    )
    assert ok is False
    assert "refusing to promote stale member-PR parts without batch tip" in why
    still_main = git.read(store, main_series.ref)
    assert still_main.files is not None
    assert (
        json.loads(still_main.files["packages-alpha.json"])["closure"]
        == "closure-new-main"
    )

    # 2. Once the batch tip carries its own proved-parts/coverage (say only for
    # packages-beta), member PR's older run 400 row must NOT overwrite main's
    # newer run 500 row for packages-alpha, while new packages-pr-only and
    # batch packages-beta both land cleanly.
    batch_series = _proved.PROVED_PARTS.series("coverage", batch_slug, leg)
    assert (
        batch_series.put(
            store,
            {
                "packages-beta.json": {
                    "schema": 1,
                    "closure": "closure-batch-beta",
                    "run": "600",
                    "files": {"b.py": {"facts": "fact-batch"}},
                },
            },
            blobs={"blobs/facts/fact-batch.json": '{"lines":[1]}'},
            message="seed batch coverage",
        )
        == ""
    )
    ok2, why2 = _proved.promote_proved_tree_to_main(
        work, proved_tree, expected_legs=(leg,), store=store
    )
    assert ok2 is True, why2
    after = git.read(store, main_series.ref)
    assert after.files is not None
    assert (
        json.loads(after.files["packages-alpha.json"])["closure"] == "closure-new-main"
    )
    assert (
        json.loads(after.files["packages-pr-only.json"])["closure"] == "closure-pr-only"
    )
    assert (
        json.loads(after.files["packages-beta.json"])["closure"] == "closure-batch-beta"
    )
    assert _proved._numeric_run(None) is None
    assert _proved._numeric_run({"run": "not-a-number"}) is None
    assert _proved._numeric_run({"run": "600"}) == 600


def test_gitlab_parallel_matrix_jobs_satisfy_verdict_and_stamp_proved_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitLab ``check: [1of2]`` / ``[2of2]`` jobs satisfy verdict & proved/trees."""
    from livery.forge import Job, Run
    from livery.forge.testing import FakeForge
    from livery.workshop import _ci_context, _triggers, read_proved_tree

    work, store = _init_repo_with_remote(tmp_path)
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nnamespace = "demo"\n'
        'extensions = ["python"]\n'
        'authors = [{ name = "A", email = "a@example.test" }]\n'
        '\n[forge]\nkind = "gitlab"\nowner = "acme"\n'
        '\n[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    git.run(work, "add", "workshop.toml")
    git.run(work, "commit", "-qm", "chore: seed gitlab contract")
    git.run(work, "push", "-q", "origin", "main")
    sha = git.run(work, "rev-parse", "HEAD").strip()
    tree_id = git.run(work, "rev-parse", "HEAD:").strip()

    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    run_obj = Run(42, "ci.yml", sha, "pull_request", "running", "")
    gitlab_jobs = (
        Job(1, "test: [1of2]", "completed", "success"),
        Job(2, "test: [2of2]", "completed", "success"),
        Job(3, "gate", "running", ""),
    )
    monkeypatch.setattr(repo.checks, "runs", lambda **_kw: (run_obj,))
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: gitlab_jobs)
    ctx = RunContext(
        forge="gitlab",
        run_id="42",
        event="pull_request",
        ref="refs/heads/feat/gitlab-shards",
        head_ref="feat/gitlab-shards",
        head_sha=sha,
        leg="",
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda: ctx)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITLAB_CI", "true")

    red = _ci_tasks.verdict_flow(repo, needs=("test",), job="gate", root=work)
    assert red == []
    _ci_tasks._stamp_green_tree(work, gitlab_jobs)  # pyright: ignore[reportPrivateUsage]

    with git.remote_snapshot(store, fetch=("proved/trees",)):
        stamped, why = read_proved_tree(work, tree_id, store=store)
    assert why == ""
    assert stamped is not None
    assert "test-ubuntu-latest-3.14" in stamped.legs

    # A failing GitLab matrix shard must mark the verdict red.
    red_jobs = (
        Job(1, "test: [1of2]", "completed", "success"),
        Job(2, "test: [2of2]", "completed", "failure"),
        Job(3, "gate", "running", ""),
    )
    monkeypatch.setattr(repo.checks, "jobs", lambda _rid: red_jobs)
    red_after = _ci_tasks.verdict_flow(repo, needs=("test",), job="gate", root=work)
    assert any("test: [2of2]" in line for line in red_after)

    # _triggers._row_matches_trigger recognizes GitLab matrix keys too.
    assert _triggers._row_matches_trigger(  # pyright: ignore[reportPrivateUsage]
        {"jobs": {"scheduled: [3.14]": {}}}, "scheduled"
    )


def test_promote_proved_tree_prunes_stale_proved_parts_via_valid_rows_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """promote_proved_tree_to_main demotes stale rows via valid-rows query."""
    from livery.workshop import _queries

    work, store = _init_repo_with_remote(tmp_path)
    sha = git.head_sha(work)
    tree_id = _proved.head_tree_id(work)
    leg = "test-ubuntu-latest-3.14"
    branch = "feat/delete-old-tests"
    branch_slug = git.slug(branch)

    # Seed main with a live row plus two stale rows (a deleted test file and a
    # legacy package-level unit) that the branch no longer carries.
    main_parts = _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg)
    assert (
        main_parts.put(
            store,
            {
                "packages-alpha.json": {
                    "unit": "packages/alpha",
                    "closure": "c-alpha-old",
                    "run": "100",
                    "parts": [],
                },
                "packages-alpha-tests-test-deleted-py.json": {
                    "unit": "packages/alpha/tests/test_deleted.py",
                    "closure": "c-deleted",
                    "run": "99",
                    "parts": [],
                },
                "tests.json": {
                    "unit": "tests",
                    "closure": "c-legacy",
                    "run": "90",
                    "parts": [],
                },
            },
            message="seed main coverage with stale rows",
        )
        == ""
    )
    branch_parts = _proved.PROVED_PARTS.series("coverage", branch_slug, leg)
    assert (
        branch_parts.put(
            store,
            {
                "packages-alpha.json": {
                    "unit": "packages/alpha",
                    "closure": "c-alpha-new",
                    "run": "101",
                    "parts": [],
                },
            },
            message="seed branch coverage",
        )
        == ""
    )

    real_answer = _queries.answer
    seen_legs: list[str] = []

    def _valid_provider(_root: Path, *, leg: str) -> frozenset[str]:
        seen_legs.append(leg)
        return frozenset({"packages-alpha.json"})

    def _fake_answer(root: Path, query: Any) -> Any:
        if query is _queries.PROVED_PARTS_VALID_ROWS:
            return {"coverage": _valid_provider}
        return real_answer(root, query)

    monkeypatch.setattr(_queries, "answer", _fake_answer)

    proved_tree = _proved.ProvedTree(
        tree=tree_id,
        branch=branch,
        run="101",
        sha=sha,
        legs=(leg,),
    )
    ok, why = _proved.promote_proved_tree_to_main(
        work, proved_tree, expected_legs=(leg,), store=store
    )
    assert ok is True, why
    assert seen_legs == [leg]

    after = git.read(store, main_parts.ref)
    assert after.files is not None
    current_rows = {
        name
        for name in after.files
        if not name.startswith("blobs/") and name.count(".") == 1
    }
    assert current_rows == {"packages-alpha.json"}
    assert json.loads(after.files["packages-alpha.json"])["closure"] == "c-alpha-new"
    # Stale rows are demoted to kept rows so concurrent runs still find them.
    assert any(
        name.endswith(".c-deleted.packages-alpha-tests-test-deleted-py.json")
        for name in after.files
    )
    assert any(name.endswith(".c-legacy.tests.json") for name in after.files)
