"""Tests for input-driven PR CI narrowing (no-check, platform-neutral, full)."""

from __future__ import annotations

import dataclasses
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from livery import git
from livery.forge import Job, Run
from livery.git.testing import counting_spawns
from livery.workshop import (
    _ci_generate,
    _ci_tasks,
    _fold,
    _packages,
    _plan,
    _proved,
    _provenance,
    _shard,
)
from livery.workshop._ci_context import RunContext, state_store
from livery.workshop._ci_generate import generate
from workshop_plans import legs_of, started
from workshop_seeds import process_seed


def _build_narrowing_workspace(
    base: Path,
    *,
    with_queue: bool = True,
    extra_extensions: tuple[str, ...] = (),
) -> None:
    """Create a multi-runner sharded workspace with python and neutral packages."""
    bare = base / "origin.git"
    bare.mkdir()
    git.run(bare, "init", "--bare", "-b", "main")

    work = base / "work"
    work.mkdir()
    git.run(work, "init", "-b", "main")
    git.run(work, "config", "user.name", "Test User")
    git.run(work, "config", "user.email", "test@example.com")
    git.run(work, "config", "commit.gpgsign", "false")
    git.run(work, "remote", "add", "origin", str(bare))

    ext_list = ["astro", *(["queue"] if with_queue else []), *extra_extensions]
    extensions = "[" + ", ".join(f'"{name}"' for name in ext_list) + "]"
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        f"extensions = {extensions}\n\n"
        "[forge]\n"
        'kind = "github"\n'
        'owner = "acme"\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n'
        'shards = { "ubuntu-latest" = 2, "macos-latest" = 2, "windows-latest" = 2 }\n'
        "affected-legs = true\n",
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )

    # Regular cross-platform package.
    alpha = work / "packages" / "alpha"
    (alpha / "src" / "alpha").mkdir(parents=True)
    (alpha / "docs" / "examples").mkdir(parents=True)
    (alpha / "tests").mkdir(parents=True)
    (alpha / "workshop.toml").write_text(
        'name = "demo-alpha"\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    (alpha / "src" / "alpha" / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (alpha / "docs" / "usage.md").write_text("# Usage\n", encoding="utf-8")
    (alpha / "docs" / "examples" / "demo.py").write_text(
        "print('ok')\n", encoding="utf-8"
    )
    (alpha / "tests" / "test_mod.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )

    # Platform-neutral package via explicit [ci] platform-neutral = true.
    site = work / "packages" / "site"
    (site / "src").mkdir(parents=True)
    (site / "workshop.toml").write_text(
        'name = "demo-site"\n[ci]\nplatform-neutral = true\n',
        encoding="utf-8",
    )
    (site / "src" / "index.astro").write_text("<h1>Hello</h1>\n", encoding="utf-8")

    # Astro package inheriting platform-neutral = true from extension.toml.
    astro_site = work / "packages" / "astro-site"
    (astro_site / "src").mkdir(parents=True)
    (astro_site / "workshop.toml").write_text(
        'name = "demo-astro-site"\n',
        encoding="utf-8",
    )
    (astro_site / "package.json").write_text(
        '{"name": "demo-astro-site", "version": "0.1.0",'
        ' "dependencies": {"astro": "^5.0.0"}}\n',
        encoding="utf-8",
    )
    (astro_site / "src" / "page.astro").write_text("<p>Hi</p>\n", encoding="utf-8")

    # Astro package explicitly opting OUT of platform-neutral.
    astro_opt_out = work / "packages" / "astro-native"
    (astro_opt_out / "src").mkdir(parents=True)
    (astro_opt_out / "workshop.toml").write_text(
        'name = "demo-astro-native"\n[ci]\nplatform-neutral = false\n',
        encoding="utf-8",
    )
    (astro_opt_out / "package.json").write_text(
        '{"name": "demo-astro-native", "version": "0.1.0",'
        ' "dependencies": {"astro": "^5.0.0"}}\n',
        encoding="utf-8",
    )
    (astro_opt_out / "src" / "page.astro").write_text("<p>N</p>\n", encoding="utf-8")

    (work / ".gitignore").write_text(".workshop/\n", encoding="utf-8")
    (work / "docs").mkdir()
    (work / "docs" / "index.md").write_text("# Home\n", encoding="utf-8")
    (work / "notes").mkdir()
    (work / "notes" / "init.md").write_text("# Init\n", encoding="utf-8")
    (work / "tests").mkdir()
    (work / "tests" / "test_root.py").write_text(
        "def test_root() -> None:\n    assert True\n", encoding="utf-8"
    )

    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init workspace")
    git.run(work, "push", "-u", "origin", "main")


def _init_narrowing_workspace(
    tmp_path: Path, **options: Any
) -> tuple[Path, git.StateStore]:
    """`_build_narrowing_workspace`'s rig with *options*, copied for this test."""
    process_seed(
        f"narrowing-rig-{zlib.crc32(repr(options).encode()):08x}",
        lambda base: _build_narrowing_workspace(base, **options),
        tmp_path,
    )
    work = tmp_path / "work"
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


def _fake_repo(run_id: str, sha: str, jobs: tuple[Job, ...]) -> Any:
    run = Run(
        id=int(run_id),
        workflow="ci.yml",
        head_sha=sha,
        event="pull_request",
        status="completed",
        conclusion="success",
        attempt=1,
    )
    return SimpleNamespace(
        checks=SimpleNamespace(
            runs=lambda **_kw: (run,),
            jobs=lambda _rid: jobs,
        )
    )


def _stamp_main_proved(work: Path, store: git.StateStore) -> None:
    """Stamp ``main``'s current tree as proved across all configured main legs."""
    tree = _proved.head_tree_id(work)
    sha = git.head_sha(work)
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree,
            branch="main",
            run_id="700",
            sha=sha,
            legs=_plan.main_expected_legs(work),
            store=store,
        )
        == ""
    )


def test_a_root_without_a_contract_is_classified_without_a_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No contract means no workflows, so nothing is rendered or scanned."""
    scans: list[Path] = []
    scan = _provenance._scan_workspace

    def counted(root: Path) -> _provenance._WorkspaceScan:
        scans.append(root)
        return scan(root)

    monkeypatch.setattr(_provenance, "_scan_workspace", counted)
    (tmp_path / "notes.txt").write_text("a note\n")
    _plan._classify_changes(tmp_path, (), ["notes.txt"])
    assert scans == []


def test_one_classification_renders_the_workflows_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every step's inputs are matched over one render, never one each."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro")
    work, _store = _init_narrowing_workspace(tmp_path)
    packages = _packages.discover_packages(work)
    renders: list[Path] = []

    def counted(root: Path) -> dict[str, str]:
        renders.append(root)
        return generate(root)

    monkeypatch.setattr(_ci_generate, "generate", counted)
    changed = ["notes/init.md", "README.md"]
    first = _plan._classify_changes(work, packages, changed)
    assert len(renders) == 1
    # The next classification sees the tree as it is then.
    assert _plan._classify_changes(work, packages, changed) == first
    assert len(renders) == 2


def test_classify_changes_input_driven_tiers(tmp_path: Path) -> None:
    """Every path category maps accurately from registered inputs and neutrality.

    The tree and the store stand still from the first classification to
    the last, so one scan and one listing serve them all.
    """
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro", "docs", "rumdl", "mkdocstrings")
    work, store = _init_narrowing_workspace(
        tmp_path, extra_extensions=("docs", "rumdl", "mkdocstrings")
    )
    packages = _packages.discover_packages(work)
    by_path = {pkg.path: pkg for pkg in packages}

    # Platform-neutral resolution: explicit true, astro inheritance, opt-out, unit.
    assert _packages.is_platform_neutral(by_path["packages/site"]) is True
    assert _packages.is_platform_neutral(by_path["packages/astro-site"]) is True
    assert _packages.is_platform_neutral(by_path["packages/astro-native"]) is False
    assert _packages.is_platform_neutral(by_path["packages/alpha"]) is False
    ws = _packages.workspace_suite(work)
    assert ws is not None and _packages.is_platform_neutral(ws) is False

    (work / "docs" / "assets").mkdir(parents=True, exist_ok=True)
    (work / "docs" / "assets" / "og.svg").write_text("<svg/>\n", encoding="utf-8")
    (work / "zensical.toml").write_text("site_name = 'demo'\n", encoding="utf-8")
    (work / "README.md").write_text("# Demo\n", encoding="utf-8")
    with _provenance._workspace_scan_cache(work), git.remote_snapshot(store):
        _assert_tiers(work, packages)


def _assert_tiers(work: Path, packages: tuple[_packages.Package, ...]) -> None:
    """Classify each kind of path over the open scan of *work*."""
    # Pure notes/ edit: 0 affected gated units and nothing docs reads -> skip both.
    t1 = _plan._classify_changes(work, packages, ["notes/init.md"])
    assert t1.tier == "no-check"
    assert t1.skip_check is True
    assert t1.skip_docs is True
    assert t1.single_runner is False

    # Deleting a file wakes lint.doclinks (on-removal = true, platform-neutral).
    t1_del = _plan._classify_changes(work, packages, ["notes/deleted.md"])
    assert t1_del.tier == "platform-neutral"
    assert t1_del.skip_check is False
    assert t1_del.skip_docs is True
    assert t1_del.single_runner is True

    # Non-markdown site assets/config: 0 affected gated steps, docs still runs.
    for asset_paths in (["docs/assets/og.svg"], ["zensical.toml"]):
        t_asset = _plan._classify_changes(work, packages, asset_paths)
        assert t_asset.tier == "no-check", (
            f"expected no-check for {asset_paths}, got {t_asset}"
        )
        assert t_asset.skip_check is True
        assert t_asset.skip_docs is False
        assert t_asset.single_runner is False

    # Authored markdown/docs: platform-neutral doc/markdown steps + docs build.
    for docs_paths in (
        ["docs/index.md"],
        ["packages/alpha/docs/usage.md"],
        ["README.md"],
        ["notes/init.md", "docs/index.md"],
    ):
        t2 = _plan._classify_changes(work, packages, docs_paths)
        assert t2.tier == "platform-neutral", (
            f"expected platform-neutral for {docs_paths}, got {t2}"
        )
        assert t2.skip_check is False
        assert t2.skip_docs is False
        assert t2.single_runner is True

    # Platform-neutral packages without docs changes: 1 runner, skip docs.
    for neutral_paths in (
        ["packages/site/src/index.astro"],
        ["packages/astro-site/src/page.astro"],
        ["packages/site/src/index.astro", "packages/astro-site/src/page.astro"],
        ["packages/astro-site/src/page.astro", "notes/init.md"],
    ):
        t3 = _plan._classify_changes(work, packages, neutral_paths)
        assert t3.tier == "platform-neutral", f"expected neutral for {neutral_paths}"
        assert t3.skip_check is False
        assert t3.skip_docs is True
        assert t3.single_runner is True

    # Platform-neutral package + docs page: 1 runner and docs runs.
    t3_docs = _plan._classify_changes(
        work, packages, ["packages/astro-site/src/page.astro", "docs/index.md"]
    )
    assert t3_docs.tier == "platform-neutral"
    assert t3_docs.skip_check is False
    assert t3_docs.skip_docs is False
    assert t3_docs.single_runner is True

    # Empty diff plans no-check (skip check and docs).
    t_empty = _plan._classify_changes(work, packages, [])
    assert t_empty.tier == "no-check"
    assert t_empty.skip_check is True
    assert t_empty.skip_docs is True

    # Full matrix: code, examples, .py docs scripts, fixtures, opt-out, root config.
    for full_paths, expect_skip_docs in (
        (["packages/alpha/src/alpha/mod.py"], True),
        (["packages/alpha/docs/examples/demo.py"], False),
        (["docs/scripts/generate.py"], False),
        (["packages/alpha/docs/generate.py"], True),
        (["packages/alpha/tests/fixtures/sample.md"], True),
        (["packages/astro-native/src/page.astro"], True),
        (
            ["packages/astro-site/src/page.astro", "packages/alpha/src/alpha/mod.py"],
            True,
        ),
        (["packages/astro-site/src/page.astro", "tests/test_root.py"], True),
        (["packages/astro-site/src/page.astro", ".github/workflows/ci.yml"], True),
        (["workshop.toml"], True),
        ([".github/workflows/ci.yml"], True),
    ):
        t4 = _plan._classify_changes(work, packages, full_paths)
        assert t4.tier == "full", f"expected full for {full_paths}, got {t4}"
        assert t4.skip_check is False
        assert t4.skip_docs is expect_skip_docs, (
            f"skip_docs mismatch for {full_paths}: got {t4}"
        )
        assert t4.single_runner is False


def test_notes_only_pr_end_to_end_to_main_queue_narrowing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pure notes PR skips check+docs, carries proved base legs, passes main."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("docs", "rumdl")
    work, store = _init_narrowing_workspace(
        tmp_path, with_queue=True, extra_extensions=("docs", "rumdl")
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._plan.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_tasks.state_store", lambda _r: store)
    _stamp_main_proved(work, store)

    git.run(work, "checkout", "-q", "-b", "docs/add-note")
    (work / "notes" / "20261208-design.md").write_text("# Design\n", encoding="utf-8")
    git.run(work, "add", "notes/20261208-design.md")
    git.run(work, "commit", "-q", "-m", "docs(notes): add design note")
    pr_sha = git.head_sha(work)
    pr_tree = _proved.head_tree_id(work)

    pr_run = RunContext(
        forge="github",
        run_id="801",
        event="pull_request",
        ref="refs/pull/10/merge",
        head_sha=pr_sha,
        base_ref="main",
        head_ref="docs/add-note",
        pull_request=10,
    )
    out = tmp_path / "pr_output.txt"
    _matrix, planned = _plan.plan_ci(work, run=pr_run, output=out, store=store)
    assert planned == {}
    lines = out.read_text("utf-8").splitlines()
    assert "docs" not in started(lines)
    assert "test" not in started(lines)

    narrowed, why = _shard.read_narrowed_plan(work, "801", store=store)
    assert why == ""
    assert narrowed == _shard.NarrowedPlan(
        tier="no-check",
        tree=pr_tree,
        skip_check=True,
        skip_docs=True,
    )

    # Gate: fold and ci.verdict succeed cleanly with every leg skipped.
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    _fold.fold_run(work, pr_run)

    repo = _fake_repo(
        "801",
        pr_sha,
        (
            Job(id=1, name="plan", status="completed", conclusion="success"),
            Job(id=2, name="base", status="completed", conclusion="skipped"),
            Job(id=3, name="test", status="completed", conclusion="skipped"),
            Job(id=4, name="gate", status="running", conclusion=""),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo, work))
    _ci_tasks.ci_verdict(needs="plan,base,test")

    # Proved tree carried all main_expected_legs from the proved merge base.
    stamped, stamp_why = _proved.read_proved_tree(work, pr_tree, store=store)
    assert stamp_why == ""
    assert stamped is not None
    assert set(stamped.legs) == set(_plan.main_expected_legs(work))

    # Merge to main: push promotes the proved tree and folds cleanly!
    git.run(work, "checkout", "-q", "main")
    git.run(work, "merge", "-q", "--ff-only", "docs/add-note")
    main_sha = git.head_sha(work)
    assert _proved.head_tree_id(work) == pr_tree

    main_run = RunContext(
        forge="github",
        run_id="802",
        event="push",
        ref="refs/heads/main",
        head_sha=main_sha,
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: main_run)
    _fold.fold_run(work, main_run)
    verified, plan_why = _shard.read_verified_plan(work, "802", store=store)
    assert plan_why == ""
    assert verified is not None and verified.tree == pr_tree


def test_docs_only_pr_skips_check_requires_docs_and_stamps_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Site asset PR skips check, requires docs job, and carries proved base legs."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("docs")
    work, store = _init_narrowing_workspace(
        tmp_path, with_queue=True, extra_extensions=("docs",)
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._plan.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_tasks.state_store", lambda _r: store)
    _stamp_main_proved(work, store)

    git.run(work, "checkout", "-q", "-b", "docs/update-asset")
    (work / "docs" / "assets").mkdir(parents=True, exist_ok=True)
    (work / "docs" / "assets" / "logo.svg").write_text("<svg/>\n", encoding="utf-8")
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "docs: add logo asset")
    pr_sha = git.head_sha(work)
    pr_tree = _proved.head_tree_id(work)

    pr_run = RunContext(
        forge="github",
        run_id="811",
        event="pull_request",
        ref="refs/pull/11/merge",
        head_sha=pr_sha,
        base_ref="main",
        head_ref="docs/update-asset",
        pull_request=11,
    )
    out = tmp_path / "docs_pr_output.txt"
    _matrix, planned = _plan.plan_ci(work, run=pr_run, output=out, store=store)
    assert planned == {}
    lines = out.read_text("utf-8").splitlines()
    assert "docs" in started(lines)
    assert "test" not in started(lines)

    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    _fold.fold_run(work, pr_run)

    # If base (which carries the docs build) was skipped, the verdict is red.
    repo_bad = _fake_repo(
        "811",
        pr_sha,
        (
            Job(id=1, name="plan", status="completed", conclusion="success"),
            Job(id=2, name="base", status="completed", conclusion="skipped"),
            Job(id=3, name="test", status="completed", conclusion="skipped"),
        ),
    )
    red = _ci_tasks.verdict_flow(
        repo_bad, needs=("plan", "base", "test"), job="gate", root=work
    )
    assert any("base: skipped" in line for line in red)

    # With base=success, ci.verdict passes and carries proved base legs.
    repo_ok = _fake_repo(
        "811",
        pr_sha,
        (
            Job(id=1, name="plan", status="completed", conclusion="success"),
            Job(id=2, name="base", status="completed", conclusion="success"),
            Job(id=3, name="test", status="completed", conclusion="skipped"),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo_ok, work))
    _ci_tasks.ci_verdict(needs="plan,base,test")

    stamped, why = _proved.read_proved_tree(work, pr_tree, store=store)
    assert why == "" and stamped is not None
    assert set(stamped.legs) == set(_plan.main_expected_legs(work))


def test_platform_neutral_pr_narrows_to_first_runner_and_respects_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Platform-neutral PR plans 1 runner (1 shard) and carries proved base legs."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro", "docs")
    work, store = _init_narrowing_workspace(
        tmp_path, with_queue=True, extra_extensions=("docs",)
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._plan.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_tasks.state_store", lambda _r: store)
    monkeypatch.setattr(
        "livery.workshop._sdk_host.discover_step_units_map", lambda *_a, **_kw: {}
    )
    _stamp_main_proved(work, store)

    git.run(work, "checkout", "-q", "-b", "feat/astro-page")
    (work / "packages" / "astro-site" / "src" / "page.astro").write_text(
        "<p>Updated</p>\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "feat(astro-site): update page")
    pr_sha = git.head_sha(work)
    pr_tree = _proved.head_tree_id(work)

    pr_run = RunContext(
        forge="github",
        run_id="821",
        event="pull_request",
        ref="refs/pull/12/merge",
        head_sha=pr_sha,
        base_ref="main",
        head_ref="feat/astro-page",
        pull_request=12,
    )
    out = tmp_path / "neutral_output.txt"
    matrix, planned = _plan.plan_ci(work, run=pr_run, output=out, store=store)
    assert planned == {"test-ubuntu-latest-3.14": 1}
    assert [entry["os"] for entry in legs_of(matrix, "test")] == ["ubuntu-latest"]
    assert legs_of(matrix, "base")
    lines = out.read_text("utf-8").splitlines()
    assert "docs" not in started(lines)
    assert "test" in started(lines)

    # ci.verdict with ubuntu-latest green carries proved base legs onto proved/trees.
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    repo = _fake_repo(
        "821",
        pr_sha,
        (
            Job(id=1, name="plan", status="completed", conclusion="success"),
            Job(id=2, name="base", status="completed", conclusion="success"),
            Job(
                id=3,
                name="test (ubuntu-latest, 3.14)",
                status="completed",
                conclusion="success",
            ),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo, work))
    _ci_tasks.ci_verdict(needs="plan,base,test")
    stamped, why = _proved.read_proved_tree(work, pr_tree, store=store)
    assert why == "" and stamped is not None
    assert set(stamped.legs) == set(_plan.main_expected_legs(work))

    # Guardrail: workflow_dispatch forces all 3 runners.
    dispatch_run = RunContext(
        forge="github",
        run_id="823",
        event="workflow_dispatch",
        ref="refs/heads/feat/astro-page",
        head_sha=pr_sha,
    )
    # It reads no proof, so it lists no remote.
    with counting_spawns() as spawned:
        _m_disp, planned_disp = _plan.plan_ci(work, run=dispatch_run, store=store)
    assert spawned["git ls-remote"] == 0, spawned
    assert set(planned_disp) == set(_plan.main_expected_legs(work))


@pytest.mark.parametrize(
    ("main_check", "with_queue", "expect_main_push"),
    [("never", True, False), ("if-unproved", False, True)],
)
def test_rendered_ci_yml_wires_skip_docs_and_preserves_main_push(
    tmp_path: Path, main_check: str, with_queue: bool, expect_main_push: bool
) -> None:
    """Generated ci.yml wires plan -> legs -> gate, the docs in a leg, & main-check."""
    from workshop_installed import skip_unless_installed

    if with_queue:
        skip_unless_installed("queue")
    root = tmp_path / main_check
    root.mkdir()
    exts = '["queue"]' if with_queue else "[]"
    (root / "workshop.toml").write_text(
        f'[workspace]\nname = "demo"\nextensions = {exts}\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "windows-latest"]\n'
        'python-versions = ["3.14"]\n'
        'shards = { "windows-latest" = 2 }\n'
        f'main-check = "{main_check}"\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    pkg = root / "packages" / "alpha"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "demo-alpha"\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    from livery.workshop._triggers import Job as TriggerJob
    from livery.workshop._triggers import contribute_job, restore, snapshot

    saved = snapshot()
    try:
        contribute_job(
            "pull-request",
            TriggerJob("docs", fetch="tags"),
            entries=(),
            extension="docs",
            gates=True,
        )
        rendered = generate(root)[".github/workflows/ci.yml"]
    finally:
        restore(saved)
    doc = yaml.safe_load(rendered)
    jobs = doc["jobs"]
    assert jobs["plan"]["outputs"]["legs"] == "${{ steps.plan.outputs.legs }}"
    assert list(jobs) == ["plan", "legs", "gate"]
    assert jobs["legs"]["if"] == "needs.plan.outputs.legs == 'true'"
    docs = [step for step in jobs["legs"]["steps"] if "--job=docs" in str(step)]
    assert [step["if"] for step in docs] == ["matrix.builds_docs == '1'"]
    push_branches = (
        (doc.get("on") or doc.get(True) or {}).get("push", {}).get("branches", [])
    )
    if expect_main_push:
        assert "main" in push_branches
    else:
        assert "main" not in push_branches


def test_notes_addition_skips_check_with_toolroom_registry_and_stale_root_dir_reads(
    tmp_path: Path,
) -> None:
    """Adding notes/foo.md skips check with toolroom-registry and stale root dirs."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("docs", "rumdl", "mkdocstrings", "toolroom-registry")
    work, store = _init_narrowing_workspace(
        tmp_path,
        with_queue=True,
        extra_extensions=("docs", "rumdl", "mkdocstrings", "toolroom-registry"),
    )
    base_sha = git.head_sha(work)
    packages = _packages.discover_packages(work)

    # Record an unrelated item holding a stale/cross-OS "." directory digest.
    root_dir_obs = _proved.Observation(
        step="test.pytest",
        target="packages/alpha/tests/test_mod.py",
        verdict=_proved.GREEN,
        fingerprint="fp-alpha-root-dir",
        platform=_proved.Platform(os="ubuntu-latest", image="", python="3.14"),
        run="901",
        sha=base_sha,
        branch="main",
        read_set=_proved.ItemReadSet(
            files={}, dirs={".": "stale-cross-os-root-digest"}
        ),
    )
    assert (
        _proved.write_observations(
            work,
            [root_dir_obs],
            base=_proved.MAIN,
            leg="test-ubuntu-latest-3.14",
            store=store,
        )
        == ""
    )

    # Add a new note under existing notes/ on a feature branch.
    git.run(work, "checkout", "-q", "-b", "docs/add-note-2333")
    (work / "notes" / "foo.md").write_text("# Note\n", encoding="utf-8")
    git.run(work, "add", "notes/foo.md")
    git.run(work, "commit", "-q", "-m", "docs(notes): add foo")

    # Both with before=base_sha and without before, adding notes/foo.md does not
    # touch "." and does not trigger security.toolroom-keys or immutability.
    for before_arg in (base_sha, ""):
        res = _plan._classify_changes(
            work, packages, ["notes/foo.md"], before=before_arg, store=store
        )
        assert res.tier == "no-check", (before_arg, res)
        assert res.skip_check is True
        assert res.skip_docs is True

    # Editing keys.cbor, immutability.jsonl, or records/** wakes the matching
    # toolroom-registry security steps (while notes/foo.md wakes neither).
    from livery.workshop import _influence

    active_by_name = {rec.name: rec for rec in _plan._active_gated_steps(work)}
    keys_step = active_by_name["security.toolroom-keys"]
    immut_step = active_by_name["security.toolroom-immutability"]
    assert keys_step.inputs is not None and immut_step.inputs is not None
    assert not _influence.select(
        keys_step.inputs, _influence.Changes(work, ("notes/foo.md",))
    ).runs
    assert not _influence.select(
        immut_step.inputs, _influence.Changes(work, ("notes/foo.md",))
    ).runs
    assert _influence.select(
        keys_step.inputs,
        _influence.Changes(work, ("packages/toolroom-registry/keys.cbor",)),
    ).whole
    assert _influence.select(
        immut_step.inputs,
        _influence.Changes(work, ("packages/toolroom-registry/immutability.jsonl",)),
    ).whole
    assert _influence.select(
        immut_step.inputs,
        _influence.Changes(
            work, ("packages/toolroom-registry/records/ruff.record.toml",)
        ),
    ).whole

    # Adding keys.cbor inside a platform-neutral package's src/ wakes
    # security.toolroom-keys without escalating to full.
    (work / "packages" / "site" / "src" / "keys.cbor").write_bytes(b"\xa0")
    keys_res = _plan._classify_changes(
        work, packages, ["packages/site/src/keys.cbor"], before=base_sha, store=store
    )
    assert keys_res.tier == "platform-neutral"
    assert keys_res.skip_check is False
    assert "security.toolroom-keys" in keys_res.reason
    (work / "packages" / "site" / "src" / "keys.cbor").unlink()

    # Adding a brand-new top-level directory wakes the item watching "."!
    (work / "records").mkdir()
    (work / "records" / "ruff.record.toml").write_text(
        "name = 'ruff'\n", encoding="utf-8"
    )
    rec_res = _plan._classify_changes(
        work,
        packages,
        ["records/ruff.record.toml"],
        before=base_sha,
        store=store,
    )
    assert rec_res.tier == "full"
    assert rec_res.skip_check is False

    # And an item explicitly watching "notes" IS woken by adding notes/foo.md.
    notes_dir_obs = _proved.Observation(
        step="test.pytest",
        target="tests/test_root.py",
        verdict=_proved.GREEN,
        fingerprint="fp-root-notes-dir",
        platform=_proved.Platform(os="ubuntu-latest", image="", python="3.14"),
        run="902",
        sha=base_sha,
        branch="main",
        read_set=_proved.ItemReadSet(files={}, dirs={"notes": "old-notes-digest"}),
    )
    assert (
        _proved.write_observations(
            work,
            [notes_dir_obs],
            base=_proved.MAIN,
            leg="test-ubuntu-latest-3.14",
            store=store,
        )
        == ""
    )
    woke = _plan._classify_changes(
        work, packages, ["notes/foo.md"], before=base_sha, store=store
    )
    assert woke.tier == "full"
    assert woke.skip_check is False


def test_always_inputs_step_marks_pr_affected_even_on_notes_only_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gated step declaring inputs = { always = true } always runs on PRs."""
    from livery.workshop import _influence, _steps

    work, store = _init_narrowing_workspace(tmp_path, with_queue=True)
    packages = _packages.discover_packages(work)
    base_sha = git.head_sha(work)

    # Baseline without an always-on step: notes/init.md is no-check.
    plain = _plan._classify_changes(
        work, packages, ["notes/init.md"], before=base_sha, store=store
    )
    assert plain.tier == "no-check"
    assert plain.skip_check is True

    always_inputs = _influence.Inputs(always=True)
    always_step = _steps.StepRecord(
        "always-audit",
        "security",
        lambda _ctx: None,
        scope=_steps.WORKSPACE,
        variants=(),
        inputs=always_inputs,
    )
    assert (
        _influence.select(always_inputs, _influence.Changes(work, ("notes/init.md",)))
        == _influence.WHOLE
    )
    orig_active = _plan._active_gated_steps
    monkeypatch.setattr(
        _plan,
        "_active_gated_steps",
        lambda root: (*orig_active(root), always_step),
    )
    marked = _plan._classify_changes(
        work, packages, ["notes/init.md"], before=base_sha, store=store
    )
    assert marked.tier == "platform-neutral"
    assert marked.skip_check is False
    assert "security.always-audit" in marked.reason


def test_batch_provenance_extended_fields_and_legacy_backwards_compat(
    tmp_path: Path,
) -> None:
    """BatchProvenance round-trips narrowing flags and defaults legacy rows to False."""
    work, store = _init_narrowing_workspace(tmp_path)
    sha = git.head_sha(work)

    # Legacy payload lacking new narrowing keys parses cleanly.
    legacy = _proved.BatchProvenance.from_dict(
        {
            "batch_id": "legacy01",
            "branch": "livery-queue/batch-legacy01",
            "base_sha": sha,
            "members": [1, 2],
            "member_bases": ["feat/a"],
        }
    )
    assert legacy is not None
    assert legacy.base_sha == sha
    assert legacy.skip_docs is False
    assert legacy.platform_neutral is False
    assert legacy.skip_check is False

    # Full extended BatchProvenance round-trips through QUEUE_BATCHES.
    extended = _proved.BatchProvenance(
        batch_id="ext00001",
        branch="livery-queue/batch-ext00001",
        base_sha=sha,
        members=(10, 11),
        member_bases=("feat/one", "feat/two"),
        skip_docs=True,
        platform_neutral=True,
        skip_check=False,
    )
    assert _proved.write_batch_provenance(work, extended, store=store) == ""
    loaded, why = _proved.read_batch_provenance(
        work, "livery-queue/batch-ext00001", store=store
    )
    assert why == ""
    assert loaded is not None
    assert loaded.base_sha == sha
    assert loaded.skip_docs is True
    assert loaded.platform_neutral is True
    assert loaded.skip_check is False


def test_is_tree_proved_refusals_and_happy_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """is_tree_proved rejects missing, degraded, partial, and escaped trees."""
    from datetime import UTC, datetime

    work, store = _init_narrowing_workspace(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    tree = _proved.head_tree_id(work)
    sha = git.head_sha(work)
    all_legs = _plan.main_expected_legs(work)

    # Refusal: empty tree, missing contract, or unstamped tree.
    assert _proved.is_tree_proved(work, "", store=store, fetch=False) is False
    assert _proved.is_tree_proved(tmp_path, tree, store=store, fetch=False) is False
    assert _proved.is_tree_proved(work, tree, store=store, fetch=False) is False

    # Refusal: partial leg coverage.
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree,
            branch="feat/partial",
            run_id="900",
            sha=sha,
            legs=all_legs[:1],
            store=store,
        )
        == ""
    )
    assert _proved.is_tree_proved(work, tree, store=store) is False

    # Refusal: degraded stamp even when leg list is populated.
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree,
            branch="feat/degraded",
            run_id="901",
            sha=sha,
            legs=all_legs,
            degraded=("macos-latest",),
            store=store,
        )
        == ""
    )
    assert _proved.is_tree_proved(work, tree, store=store) is False

    # Happy path: direct non-degraded stamp covering all configured legs.
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=tree,
            branch="feat/clean",
            run_id="902",
            sha=sha,
            legs=all_legs,
            store=store,
        )
        == ""
    )
    assert _proved.is_tree_proved(work, tree, store=store) is True

    # Happy path: batch-member referencing a valid non-degraded direct batch_tree.
    member_tree = "b" * 40
    assert (
        _proved.stamp_batch_proved_trees(
            work,
            tip_tree=tree,
            member_trees=(member_tree,),
            branch="livery-queue/batch-clean",
            run_id="903",
            sha=sha,
            legs=all_legs,
            store=store,
        )
        == ""
    )
    assert _proved.is_tree_proved(work, member_tree, store=store) is True

    # Refusal: active escape invalidates proved-tree fast-path.
    escape = _proved.Escape(
        unit="test.pytest@packages/alpha/tests/test_mod.py",
        item="packages/alpha/tests/test_mod.py",
        package="packages/alpha",
        changed_files=("packages/alpha/src/alpha/mod.py",),
        contract_digest="",
        item_digest="",
        when=datetime.now(UTC).isoformat(),
    )
    assert _proved.record_escapes(work, [escape], store=store) == ""
    assert _proved.is_tree_proved(work, tree, store=store) is False


def test_plan_legs_queue_push_proved_tree_early_out_and_degraded_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queue push early-outs skip_check+skip_docs on proved tree; refuses degraded."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro", "queue")
    work, store = _init_narrowing_workspace(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._plan.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_tasks.state_store", lambda _r: store)
    monkeypatch.setattr(
        "livery.workshop._sdk_host.discover_step_units_map", lambda *_a, **_kw: {}
    )

    base_sha = git.head_sha(work)
    git.run(work, "checkout", "-q", "-b", "livery-queue/batch-proved01")
    (work / "packages" / "alpha" / "src" / "alpha" / "mod.py").write_text(
        "X = 2\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "feat(alpha): change mod")
    batch_sha = git.head_sha(work)
    batch_tree = _proved.head_tree_id(work)
    all_legs = _plan.main_expected_legs(work)

    # Refusal: degraded stamp on batch_tree must NOT early-out.
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=batch_tree,
            branch="feat/alpha",
            run_id="910",
            sha=batch_sha,
            legs=all_legs,
            degraded=("windows-latest",),
            store=store,
        )
        == ""
    )
    degraded_run = RunContext(
        forge="github",
        run_id="911",
        event="push",
        ref="refs/heads/livery-queue/batch-proved01",
        head_sha=batch_sha,
    )
    out_deg = tmp_path / "queue_degraded.txt"
    _m_deg, planned_deg = _plan.plan_ci(
        work, run=degraded_run, output=out_deg, store=store
    )
    assert set(planned_deg) == set(all_legs)
    assert "test" in started(out_deg.read_text("utf-8").splitlines())

    # Happy path: non-degraded stamp covering all expected legs early-outs both.
    assert (
        _proved.stamp_proved_tree(
            work,
            tree_id=batch_tree,
            branch="feat/alpha",
            run_id="912",
            sha=batch_sha,
            legs=all_legs,
            store=store,
        )
        == ""
    )
    member_tree = "c" * 40
    assert (
        _proved.write_batch_provenance(
            work,
            _proved.BatchProvenance(
                batch_id="proved01",
                branch="livery-queue/batch-proved01",
                base_sha=base_sha,
                members=(1, 2),
                member_bases=("feat/alpha", "feat/beta"),
                expected_trees=(member_tree, batch_tree),
            ),
            store=store,
        )
        == ""
    )
    queue_run = RunContext(
        forge="github",
        run_id="913",
        event="push",
        ref="refs/heads/livery-queue/batch-proved01",
        head_sha=batch_sha,
    )
    out_ok = tmp_path / "queue_proved.txt"
    _m_ok, planned_ok = _plan.plan_ci(work, run=queue_run, output=out_ok, store=store)
    assert planned_ok == {}
    lines = out_ok.read_text("utf-8").splitlines()
    assert "docs" not in started(lines)
    assert "test" not in started(lines)

    verified, plan_why = _shard.read_verified_plan(work, "913", store=store)
    assert plan_why == ""
    assert verified == _shard.VerifiedPlan(
        tree=batch_tree,
        branch="feat-alpha",
        run="912",
        kind="direct",
        superseded=False,
        skip_docs=True,
    )

    # Gate (fold + ci.verdict) succeeds with every leg skipped and stamps member.
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: queue_run)
    _fold.fold_run(work, queue_run)
    repo = _fake_repo(
        "913",
        batch_sha,
        (
            Job(id=1, name="plan", status="completed", conclusion="success"),
            Job(id=2, name="base", status="completed", conclusion="skipped"),
            Job(id=3, name="test", status="completed", conclusion="skipped"),
            Job(id=4, name="gate", status="running", conclusion=""),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo, work))
    _ci_tasks.ci_verdict(needs="plan,base,test")

    # Tip keeps its original proving branch; missing member tree is stamped.
    tip_after, _ = _proved.read_proved_tree(work, batch_tree, store=store)
    assert tip_after is not None and tip_after.branch == "feat-alpha"
    member_after, _ = _proved.read_proved_tree(work, member_tree, store=store)
    assert member_after is not None
    assert member_after.kind == _proved.PROVED_TREE_BATCH_MEMBER
    assert member_after.batch_tree == batch_tree


def test_plan_legs_queue_push_narrows_using_batch_provenance_base_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queue pushes narrow against BatchProvenance.base_sha."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro", "docs", "rumdl")
    work, store = _init_narrowing_workspace(
        tmp_path, with_queue=True, extra_extensions=("astro", "docs", "rumdl")
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._plan.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_tasks.state_store", lambda _r: store)
    monkeypatch.setattr(
        "livery.workshop._sdk_host.discover_step_units_map", lambda *_a, **_kw: {}
    )
    _stamp_main_proved(work, store)
    base_sha = git.head_sha(work)
    all_legs = _plan.main_expected_legs(work)

    # 1. Platform-neutral queue batch narrows to runners[0] (1 shard) and skips docs.
    git.run(work, "checkout", "-q", "-b", "livery-queue/batch-neutral01")
    (work / "packages" / "astro-site" / "src" / "page.astro").write_text(
        "<p>Queue batch</p>\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "feat(astro-site): queue batch update")
    neutral_sha = git.head_sha(work)
    neutral_tree = _proved.head_tree_id(work)
    assert (
        _proved.write_batch_provenance(
            work,
            _proved.BatchProvenance(
                batch_id="neutral01",
                branch="livery-queue/batch-neutral01",
                base_sha=base_sha,
                members=(21,),
                member_bases=("feat/astro-page",),
                expected_trees=(neutral_tree,),
            ),
            store=store,
        )
        == ""
    )
    neutral_run = RunContext(
        forge="github",
        run_id="921",
        event="push",
        ref="refs/heads/livery-queue/batch-neutral01",
        head_sha=neutral_sha,
    )
    out_neutral = tmp_path / "queue_neutral.txt"
    # The tree's proof, the batch, the recorded items and the proved rows
    # are four reads of the store, and one listing of its remote.
    with counting_spawns() as spawned:
        matrix_n, planned_n = _plan.plan_ci(
            work, run=neutral_run, output=out_neutral, store=store
        )
    assert spawned["git ls-remote"] == 1, spawned
    assert planned_n == {"test-ubuntu-latest-3.14": 1}
    assert [entry["os"] for entry in legs_of(matrix_n, "test")] == ["ubuntu-latest"]
    assert legs_of(matrix_n, "base")
    lines_n = out_neutral.read_text("utf-8").splitlines()
    assert "docs" not in started(lines_n)
    assert "test" in started(lines_n)

    # ci.verdict carries unrun legs from BatchProvenance.base_sha onto proved/trees!
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: neutral_run)
    repo_n = _fake_repo(
        "921",
        neutral_sha,
        (
            Job(id=1, name="plan", status="completed", conclusion="success"),
            Job(id=2, name="base", status="completed", conclusion="success"),
            Job(
                id=3,
                name="test (ubuntu-latest, 3.14)",
                status="completed",
                conclusion="success",
            ),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo_n, work))
    _ci_tasks.ci_verdict(needs="plan,base,test")
    stamped_n, stamp_why = _proved.read_proved_tree(work, neutral_tree, store=store)
    assert stamp_why == "" and stamped_n is not None
    assert set(stamped_n.legs) == set(all_legs)

    # 2. Non-docs code batch runs all runners and skips docs.
    git.run(work, "checkout", "-q", "-B", "livery-queue/batch-code01", base_sha)
    (work / "packages" / "alpha" / "src" / "alpha" / "mod.py").write_text(
        "X = 99\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "feat(alpha): code only")
    code_sha = git.head_sha(work)
    assert (
        _proved.write_batch_provenance(
            work,
            _proved.BatchProvenance(
                batch_id="code01",
                branch="livery-queue/batch-code01",
                base_sha=base_sha,
                members=(23,),
            ),
            store=store,
        )
        == ""
    )
    code_run = RunContext(
        forge="github",
        run_id="923",
        event="push",
        ref="refs/heads/livery-queue/batch-code01",
        head_sha=code_sha,
    )
    out_code = tmp_path / "queue_code.txt"
    _m_code, planned_code = _plan.plan_ci(
        work, run=code_run, output=out_code, store=store
    )
    assert set(planned_code) == set(all_legs)
    lines_code = out_code.read_text("utf-8").splitlines()
    assert "test" in started(lines_code)
    assert "docs" not in started(lines_code)

    # 4. Pure notes queue batch starts no leg.
    git.run(work, "checkout", "-q", "-B", "livery-queue/batch-notes01", base_sha)
    (work / "notes" / "queue-note.md").write_text("# Queue Note\n", encoding="utf-8")
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "docs(notes): queue note")
    notes_sha = git.head_sha(work)
    assert (
        _proved.write_batch_provenance(
            work,
            _proved.BatchProvenance(
                batch_id="notes01",
                branch="livery-queue/batch-notes01",
                base_sha=base_sha,
                members=(24,),
            ),
            store=store,
        )
        == ""
    )
    notes_run = RunContext(
        forge="github",
        run_id="924",
        event="push",
        ref="refs/heads/livery-queue/batch-notes01",
        head_sha=notes_sha,
    )
    out_notes = tmp_path / "queue_notes.txt"
    _m_notes, planned_notes = _plan.plan_ci(
        work, run=notes_run, output=out_notes, store=store
    )
    assert planned_notes == {}
    lines_notes = out_notes.read_text("utf-8").splitlines()
    assert "docs" not in started(lines_notes)
    assert "test" not in started(lines_notes)

    # 5. Missing provenance fails open to full matrix.
    missing_run = RunContext(
        forge="github",
        run_id="925",
        event="push",
        ref="refs/heads/livery-queue/batch-missing99",
        head_sha=notes_sha,
    )
    out_missing = tmp_path / "queue_missing.txt"
    _m_miss, planned_miss = _plan.plan_ci(
        work, run=missing_run, output=out_missing, store=store
    )
    assert set(planned_miss) == set(all_legs)
    assert "docs" in started(out_missing.read_text("utf-8").splitlines())


def test_classify_changes_defers_zero_hit_test_dependents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1-hop ``test_dependents`` with ``selection="on"`` stay neutral at 0 hits."""
    from livery.workshop import _packages as _pkgs

    work, store = _init_narrowing_workspace(tmp_path)
    seed_dir = work / "packages" / "neutral-ext"
    (seed_dir / "src").mkdir(parents=True)
    (seed_dir / "workshop.toml").write_text(
        'name = "neutral-ext"\n[ci]\nplatform-neutral = true\n',
        encoding="utf-8",
    )
    (seed_dir / "src" / "ext.py").write_text("X = 1\n", encoding="utf-8")

    e2e_dir = work / "packages" / "e2e"
    (e2e_dir / "tests").mkdir(parents=True)
    (e2e_dir / "workshop.toml").write_text(
        'name = "e2e"\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    (e2e_dir / "tests" / "test_e2e.py").write_text(
        "def test_ok(): pass\n", encoding="utf-8"
    )

    seed_pkg = _pkgs.Package(
        name="neutral-ext",
        path="packages/neutral-ext",
        directory=seed_dir,
        depends=(),
        platform_neutral=True,
    )
    e2e_pkg = _pkgs.Package(
        name="e2e",
        path="packages/e2e",
        directory=e2e_dir,
        depends=(_pkgs.Edge(path="packages/neutral-ext", floor="", kind="test"),),
        platform_neutral=False,
        test_selection="on",
    )
    packages = (seed_pkg, e2e_pkg)

    # 0 recorded hits -> stays platform-neutral (single_runner=True).
    monkeypatch.setattr(_plan, "affected_recorded_items", lambda *_a, **_kw: ({}, ""))
    neutral = _plan._classify_changes(
        work, packages, ["packages/neutral-ext/src/ext.py"], store=store
    )
    assert neutral.tier == "platform-neutral"
    assert neutral.single_runner is True

    # Hit inside e2e -> widens back to full (single_runner=False).
    monkeypatch.setattr(
        _plan,
        "affected_recorded_items",
        lambda *_a, **_kw: ({"test.pytest": ("packages/e2e/tests/test_e2e.py",)}, ""),
    )
    widened = _plan._classify_changes(
        work, packages, ["packages/neutral-ext/src/ext.py"], store=store
    )
    assert widened.tier == "full"
    assert widened.single_runner is False

    # Unavailable store (store=None, no remote) keeps fail-safe full.
    git.run(work, "remote", "remove", "origin")
    offline_full = _plan._classify_changes(
        work,
        packages,
        ["packages/neutral-ext/src/ext.py"],
        store=None,
        fetch_reads=False,
    )
    assert offline_full.tier == "full"
    assert offline_full.single_runner is False

    # Cold AST proved 0 test files in e2e -> stays platform-neutral even without store.
    from livery.workshop import _graph

    monkeypatch.setattr(
        _graph,
        "affected_from_paths",
        lambda *_a, **_kw: _graph.Scope(
            packages=packages,
            tests={"packages/e2e": ()},
            test_dependents=frozenset({"packages/e2e"}),
        ),
    )
    ast_neutral = _plan._classify_changes(
        work,
        packages,
        ["packages/neutral-ext/src/ext.py"],
        store=None,
        fetch_reads=False,
    )
    assert ast_neutral.tier == "platform-neutral"
    assert ast_neutral.single_runner is True


def test_record_skipped_whole_packages_includes_unit_skipped_selectable_items(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unit-skipped ``selection='on'`` test steps record their items for coverage."""
    from livery.workshop import _packages as _pkgs
    from livery.workshop import _quality

    work = tmp_path / "ws"
    (work / "packages" / "py-rs" / "tests").mkdir(parents=True)
    (work / "packages" / "py-rs" / "workshop.toml").write_text(
        'name = "py-rs"\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    (work / "packages" / "whole" / "tests").mkdir(parents=True)
    (work / "tests").mkdir(parents=True)
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n'
        '[tests]\nselection = "on"\n',
        encoding="utf-8",
    )

    py_rs = _pkgs.Package(
        name="py-rs",
        path="packages/py-rs",
        directory=work / "packages" / "py-rs",
        depends=(),
        test_selection="on",
        test_routes=(
            _pkgs.TestRoute(paths=("tests/test_mac.py",), runners=("macos-latest",)),
        ),
    )
    whole = _pkgs.Package(
        name="whole",
        path="packages/whole",
        directory=work / "packages" / "whole",
        depends=(),
        test_selection="off",
    )
    rec_pytest: Any = SimpleNamespace(name="test.pytest", phase="test")
    rec_nextest: Any = SimpleNamespace(name="test.nextest", phase="test")
    candidates: list[tuple[Any, str]] = [
        (rec_pytest, "packages/py-rs"),
        (rec_nextest, "packages/py-rs"),
        (rec_pytest, "packages/whole"),
        (rec_pytest, "tests"),
    ]
    skip_units = frozenset(
        {
            "test.pytest@packages/py-rs",
            "test.pytest@packages/whole",
            "test.pytest@tests",
        }
    )
    listed = {
        "packages/py-rs": (
            "packages/py-rs/tests/test_linux.py",
            "packages/py-rs/tests/test_mac.py",
        ),
        "tests": ("tests/test_root.py",),
    }
    monkeypatch.setattr(
        "livery.workshop._sdk_host.discover_step_units_map",
        lambda _root, suites, **_kw: {
            "test.pytest": {
                pkg.path: listed.get(pkg.path, ())
                for pkg in suites
                if listed.get(pkg.path, ())
            }
        },
    )
    _proved.clear_ran_items(work)
    _quality._record_skipped_whole_packages(
        work,
        (py_rs, whole),
        candidates,
        skip_units,
        running_test_pkgs={"packages/py-rs"},
        known_item_fingerprints={"packages/py-rs/tests/test_linux.py": "a" * 64},
        leg="test-ubuntu-latest-3.14",
    )
    ran = _proved.read_ran_items(work)
    assert ran.narrowed is True
    assert ran.skipped == {
        "packages/py-rs/tests/test_linux.py": "a" * 64,
        "packages/whole": "",
        "tests/test_root.py": "",
    }

    # Missing lister (e.g. non-item step like test.nextest) is skipped cleanly.
    skip_only_nextest = frozenset({"test.nextest@packages/py-rs"})
    _proved.clear_ran_items(work)
    _quality._record_skipped_whole_packages(
        work,
        (py_rs,),
        [(rec_nextest, "packages/py-rs")],
        skip_only_nextest,
        running_test_pkgs=set(),
        leg="test-ubuntu-latest-3.14",
    )
    assert _proved.read_ran_items(work).skipped == {}
