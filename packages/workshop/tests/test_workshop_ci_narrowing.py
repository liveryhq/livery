"""Tests for 4-tier PR CI narrowing (notes-only, docs-only, platform-neutral, full)."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from livery import git
from livery.forge import Job, Run
from livery.workshop import (
    _ci_tasks,
    _fold,
    _graph,
    _legs,
    _packages,
    _proved,
    _shard,
)
from livery.workshop._ci_context import RunContext, state_store
from livery.workshop._ci_generate import generate
from livery.workshop._points import EVERY_RUNNER_LABEL


def _init_narrowing_workspace(
    tmp_path: Path,
    *,
    with_queue: bool = True,
) -> tuple[Path, git.StateStore]:
    """Create a multi-runner sharded workspace with python and neutral packages."""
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

    extensions = '["queue"]' if with_queue else "[]"
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        f"extensions = {extensions}\n\n"
        "[forge]\n"
        'kind = "github"\n'
        'owner = "acme"\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
        'pull-request-runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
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
        'name = "demo-alpha"\nextensions = []\n[tests]\nselection = "on"\n',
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
        'name = "demo-site"\nextensions = []\n[ci]\nplatform-neutral = true\n',
        encoding="utf-8",
    )
    (site / "src" / "index.astro").write_text("<h1>Hello</h1>\n", encoding="utf-8")

    # Astro package inheriting platform-neutral = true from extension.toml.
    astro_site = work / "packages" / "astro-site"
    (astro_site / "src").mkdir(parents=True)
    (astro_site / "workshop.toml").write_text(
        'name = "demo-astro-site"\nextensions = ["astro"]\n',
        encoding="utf-8",
    )
    (astro_site / "src" / "page.astro").write_text("<p>Hi</p>\n", encoding="utf-8")

    # Astro package explicitly opting OUT of platform-neutral.
    astro_opt_out = work / "packages" / "astro-native"
    (astro_opt_out / "src").mkdir(parents=True)
    (astro_opt_out / "workshop.toml").write_text(
        'name = "demo-astro-native"\nextensions = ["astro"]\n'
        "[ci]\nplatform-neutral = false\n",
        encoding="utf-8",
    )
    (astro_opt_out / "src" / "page.astro").write_text("<p>N</p>\n", encoding="utf-8")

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


def test_classify_pr_changes_all_four_tiers(tmp_path: Path) -> None:
    """Every path category maps accurately to one of the 4 CI narrowing tiers."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro")
    work, _store = _init_narrowing_workspace(tmp_path)
    packages = _packages.discover_packages(work)
    by_path = {pkg.path: pkg for pkg in packages}

    # Platform-neutral resolution: explicit true, astro inheritance, opt-out, unit.
    assert _packages.is_platform_neutral(by_path["packages/site"]) is True
    assert _packages.is_platform_neutral(by_path["packages/astro-site"]) is True
    assert _packages.is_platform_neutral(by_path["packages/astro-native"]) is False
    assert _packages.is_platform_neutral(by_path["packages/alpha"]) is False
    ws = _packages.workspace_suite(work)
    assert ws is not None and _packages.is_platform_neutral(ws) is False

    # Tier 1: notes/-only skips both check and docs.
    t1 = _graph.classify_pr_changes(work, packages, ["notes/20261208-plan.md"])
    assert t1.tier == "notes-only"
    assert t1.skip_check is True
    assert t1.skip_docs is True
    assert t1.single_runner is False

    # Tier 2: docs/, package docs/*.md, zensical.toml, README.md, notes+docs.
    for docs_paths in (
        ["docs/index.md"],
        ["docs/assets/og.svg"],
        ["packages/alpha/docs/usage.md"],
        ["zensical.toml"],
        ["README.md"],
        ["notes/plan.md", "docs/index.md"],
    ):
        t2 = _graph.classify_pr_changes(work, packages, docs_paths)
        assert t2.tier == "docs-only", f"expected docs-only for {docs_paths}, got {t2}"
        assert t2.skip_check is True
        assert t2.skip_docs is False
        assert t2.single_runner is False

    # Tier 3: platform-neutral packages (explicit or inherited from astro).
    for neutral_paths in (
        ["packages/site/src/index.astro"],
        ["packages/astro-site/src/page.astro"],
        ["packages/site/src/index.astro", "packages/astro-site/src/page.astro"],
        ["packages/astro-site/src/page.astro", "notes/plan.md", "docs/index.md"],
    ):
        t3 = _graph.classify_pr_changes(work, packages, neutral_paths)
        assert t3.tier == "platform-neutral", f"expected neutral for {neutral_paths}"
        assert t3.skip_check is False
        assert t3.skip_docs is False
        assert t3.single_runner is True

    # Tier 4: code, examples, .py docs scripts, test fixtures, opt-out, root config.
    for full_paths in (
        [],
        ["packages/alpha/src/alpha/mod.py"],
        ["packages/alpha/docs/examples/demo.py"],
        ["docs/scripts/generate.py"],
        ["packages/alpha/docs/generate.py"],
        ["packages/alpha/tests/fixtures/sample.md"],
        ["packages/astro-native/src/page.astro"],
        ["packages/astro-site/src/page.astro", "packages/alpha/src/alpha/mod.py"],
        ["packages/astro-site/src/page.astro", "tests/test_root.py"],
        ["packages/astro-site/src/page.astro", ".github/workflows/ci.yml"],
        ["workshop.toml"],
        [".github/workflows/ci.yml"],
    ):
        t4 = _graph.classify_pr_changes(work, packages, full_paths)
        assert t4.tier == "full", f"expected full for {full_paths}, got {t4}"
        assert t4.skip_check is False
        assert t4.skip_docs is False
        assert t4.single_runner is False


def test_notes_only_pr_end_to_end_to_main_queue_narrowing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Notes-only PR skips check+docs, stamps proved/trees, passes main narrowing."""
    work, store = _init_narrowing_workspace(tmp_path, with_queue=True)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._legs.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_tasks.state_store", lambda _r: store)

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
    _matrix, planned = _legs.plan_legs(work, run=pr_run, output=out, store=store)
    assert planned == {}
    lines = out.read_text("utf-8").splitlines()
    assert "skip_check=true" in lines
    assert "skip_docs=true" in lines

    narrowed, why = _shard.read_narrowed_plan(work, "801", store=store)
    assert why == ""
    assert narrowed == _shard.NarrowedPlan(
        tier="notes-only", tree=pr_tree, skip_check=True, skip_docs=True
    )

    # Gate: fold and ci.verdict succeed cleanly with check+docs skipped.
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    _fold.fold_run(work, pr_run)

    repo = _fake_repo(
        "801",
        pr_sha,
        (
            Job(id=1, name="legs", status="completed", conclusion="success"),
            Job(id=2, name="check", status="completed", conclusion="skipped"),
            Job(id=3, name="docs", status="completed", conclusion="skipped"),
            Job(id=4, name="gate", status="running", conclusion=""),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo, work))
    _ci_tasks.ci_verdict(needs="check,docs")

    # Proved tree was stamped with all main_expected_legs.
    stamped, stamp_why = _proved.read_proved_tree(work, pr_tree, store=store)
    assert stamp_why == ""
    assert stamped is not None
    assert set(stamped.legs) == set(_legs.main_expected_legs(work))

    # Merge to main: push passes verify_queue_main_narrowing and fold_run cleanly!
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
    verified = _legs.verify_queue_main_narrowing(
        work,
        active_run=main_run,
        expected_legs=_legs.main_expected_legs(work),
        policy="never",
        store=store,
    )
    assert verified.tree == pr_tree
    _fold.fold_run(work, main_run)


def test_docs_only_pr_skips_check_requires_docs_and_stamps_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Docs-only PR skips check, still requires docs job, and passes main narrowing."""
    work, store = _init_narrowing_workspace(tmp_path, with_queue=True)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._legs.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_tasks.state_store", lambda _r: store)

    git.run(work, "checkout", "-q", "-b", "docs/update-guide")
    (work / "docs" / "index.md").write_text("# Updated Home\n", encoding="utf-8")
    (work / "packages" / "alpha" / "docs" / "usage.md").write_text(
        "# Updated Usage\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "docs: update guide")
    pr_sha = git.head_sha(work)
    pr_tree = _proved.head_tree_id(work)

    pr_run = RunContext(
        forge="github",
        run_id="811",
        event="pull_request",
        ref="refs/pull/11/merge",
        head_sha=pr_sha,
        base_ref="main",
        head_ref="docs/update-guide",
        pull_request=11,
    )
    out = tmp_path / "docs_pr_output.txt"
    _matrix, planned = _legs.plan_legs(work, run=pr_run, output=out, store=store)
    assert planned == {}
    lines = out.read_text("utf-8").splitlines()
    assert "skip_check=true" in lines
    assert "skip_docs=false" in lines

    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    _fold.fold_run(work, pr_run)

    # If docs was skipped on a docs-only PR, verdict MUST be red!
    repo_bad = _fake_repo(
        "811",
        pr_sha,
        (
            Job(id=1, name="legs", status="completed", conclusion="success"),
            Job(id=2, name="check", status="completed", conclusion="skipped"),
            Job(id=3, name="docs", status="completed", conclusion="skipped"),
        ),
    )
    red = _ci_tasks.verdict_flow(
        repo_bad, needs=("check", "docs"), job="gate", root=work
    )
    assert any("docs: skipped" in line for line in red)

    # With docs=success, ci.verdict passes and stamps proved/trees for main.
    repo_ok = _fake_repo(
        "811",
        pr_sha,
        (
            Job(id=1, name="legs", status="completed", conclusion="success"),
            Job(id=2, name="check", status="completed", conclusion="skipped"),
            Job(id=3, name="docs", status="completed", conclusion="success"),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo_ok, work))
    _ci_tasks.ci_verdict(needs="check,docs")

    stamped, why = _proved.read_proved_tree(work, pr_tree, store=store)
    assert why == "" and stamped is not None
    assert set(stamped.legs) == set(_legs.main_expected_legs(work))


def test_platform_neutral_pr_narrows_to_first_runner_and_respects_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Platform-neutral PR plans ubuntu-latest alone and stamps all main legs."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro")
    work, store = _init_narrowing_workspace(tmp_path, with_queue=True)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._legs.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_tasks.state_store", lambda _r: store)
    monkeypatch.setattr(_legs, "answer", lambda _r, _q: {})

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
    matrix, planned = _legs.plan_legs(work, run=pr_run, output=out, store=store)
    assert list(planned) == ["check-ubuntu-latest-3.14"]
    assert all(entry["os"] == "ubuntu-latest" for entry in matrix["include"])
    lines = out.read_text("utf-8").splitlines()
    assert "skip_check=false" in lines
    assert "skip_docs=false" in lines

    # ci.verdict with ubuntu-latest green stamps all main_expected_legs on proved/trees.
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: pr_run)
    repo = _fake_repo(
        "821",
        pr_sha,
        (
            Job(id=1, name="legs", status="completed", conclusion="success"),
            Job(
                id=2,
                name="check (ubuntu-latest, 3.14, 1of2)",
                status="completed",
                conclusion="success",
            ),
            Job(
                id=3,
                name="check (ubuntu-latest, 3.14, 2of2)",
                status="completed",
                conclusion="success",
            ),
            Job(id=4, name="docs", status="completed", conclusion="success"),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo, work))
    _ci_tasks.ci_verdict(needs="check,docs")
    stamped, why = _proved.read_proved_tree(work, pr_tree, store=store)
    assert why == "" and stamped is not None
    assert set(stamped.legs) == set(_legs.main_expected_legs(work))

    # Guardrail 1: ci:every-runner label forces all 3 runners.
    labeled_run = dataclasses.replace(
        pr_run, run_id="822", labels=(EVERY_RUNNER_LABEL,)
    )
    _m_all, planned_all = _legs.plan_legs(work, run=labeled_run, store=store)
    assert set(planned_all) == set(_legs.main_expected_legs(work))

    # Guardrail 2: workflow_dispatch forces all 3 runners.
    dispatch_run = RunContext(
        forge="github",
        run_id="823",
        event="workflow_dispatch",
        ref="refs/heads/feat/astro-page",
        head_sha=pr_sha,
    )
    _m_disp, planned_disp = _legs.plan_legs(work, run=dispatch_run, store=store)
    assert set(planned_disp) == set(_legs.main_expected_legs(work))


@pytest.mark.parametrize(
    ("main_check", "expect_push_clause"),
    [("never", True), ("if-unproved", False)],
)
def test_rendered_ci_yml_wires_skip_docs_and_preserves_main_push(
    tmp_path: Path, main_check: str, expect_push_clause: bool
) -> None:
    """Generated ci.yml exposes skip_docs on legs and gates docs cleanly on PRs."""
    root = tmp_path / main_check
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "windows-latest"]\n'
        'pull-request-runners = ["ubuntu-latest", "windows-latest"]\n'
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
        'name = "demo-alpha"\nextensions = []\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    from livery.workshop._points import Job as PointJob
    from livery.workshop._points import contribute_job, restore, snapshot

    saved = snapshot()
    try:
        contribute_job(
            "pull-request",
            PointJob("docs", fetch="tags"),
            entries=(),
            extension="docs",
            gates=True,
        )
        rendered = generate(root)[".github/workflows/ci.yml"]
    finally:
        restore(saved)
    doc = yaml.safe_load(rendered)
    jobs = doc["jobs"]
    assert jobs["legs"]["outputs"]["skip_docs"] == "${{ steps.legs.outputs.skip_docs }}"
    assert "legs" in jobs["docs"]["needs"]
    docs_if = jobs["docs"]["if"]
    assert "needs.legs.outputs.skip_docs != 'true'" in docs_if
    if expect_push_clause:
        assert "github.event_name == 'push'" in docs_if
        assert docs_if.startswith("always() && !cancelled()")
    else:
        assert docs_if == "needs.legs.outputs.skip_docs != 'true'"
