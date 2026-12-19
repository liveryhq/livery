"""Tests for post-merge push-to-main CI narrowing."""

from __future__ import annotations

import dataclasses
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery import git
from livery.forge import Job, Run
from livery.workshop import (
    DestinationFieldSpec,
    DestinationKindSpec,
    DestinationProviderSpec,
    _ci_tasks,
    _fold,
    _graph,
    _legs,
    _packages,
    _proved,
    _shard,
    register_destination_kind,
    register_destination_provider,
)
from livery.workshop._ci_context import RunContext, state_store
from livery.workshop._ci_generate import generate
from livery.workshop._publish import MANIFESTS_DIR


def _commit_at(work: Path, message: str, *, when: datetime | None = None) -> str:
    """Stage all changes and commit with an optional deterministic timestamp."""
    git.run(work, "add", "-A")
    env = dict(os.environ)
    if when is not None:
        iso = when.astimezone(UTC).isoformat()
        env["GIT_AUTHOR_DATE"] = iso
        env["GIT_COMMITTER_DATE"] = iso
    import subprocess

    subprocess.run(
        ["git", "commit", "-q", "-m", message],
        cwd=work,
        env=env,
        check=True,
    )
    return git.head_sha(work)


def _init_post_merge_workspace(
    tmp_path: Path,
    *,
    main_check: str = "never",
    extra_toml: str = "",
    extensions: tuple[str, ...] = ("queue", "docs", "astro"),
) -> tuple[Path, git.StateStore]:
    """Create a multi-package workspace with Python + Astro packages and remote."""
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

    ext_list = "[" + ", ".join(f'"{e}"' for e in extensions) + "]"
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        f"extensions = {ext_list}\n\n"
        "[forge]\n"
        'kind = "github"\n'
        'owner = "acme"\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest"]\n'
        'python-versions = ["3.14"]\n'
        'shards = { "ubuntu-latest" = 2, "macos-latest" = 2 }\n'
        "affected-legs = true\n"
        f'main-check = "{main_check}"\n'
        f"{extra_toml}",
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )

    # Python package.
    alpha = work / "packages" / "alpha"
    (alpha / "src" / "alpha").mkdir(parents=True)
    (alpha / "tests").mkdir(parents=True)
    (alpha / "docs" / "examples").mkdir(parents=True)
    (alpha / "workshop.toml").write_text(
        'name = "demo-alpha"\nextensions = ["python"]\n',
        encoding="utf-8",
    )
    (alpha / "pyproject.toml").write_text(
        '[project]\nname = "demo-alpha"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (alpha / "src" / "alpha" / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (alpha / "tests" / "test_mod.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    (alpha / "docs" / "examples" / "demo.py").write_text(
        "print('ok')\n", encoding="utf-8"
    )

    # Astro site packages (shared web + dependent subsite + independent subsite).
    for name, depends in (
        ("website", ""),
        ("tools-site", '[[depends]]\npath = "packages/website"\n'),
        ("ext-site", ""),
    ):
        pkg = work / "packages" / name
        (pkg / "src").mkdir(parents=True)
        (pkg / "workshop.toml").write_text(
            f'name = "demo-{name}"\nextensions = ["astro"]\n{depends}',
            encoding="utf-8",
        )
        (pkg / "src" / "index.astro").write_text(f"<h1>{name}</h1>\n", encoding="utf-8")

    (work / "docs").mkdir()
    (work / "docs" / "index.md").write_text("# Home\n", encoding="utf-8")
    (work / "overrides").mkdir()
    (work / "overrides" / "main.html").write_text("<html/>\n", encoding="utf-8")
    (work / "notes").mkdir()
    (work / "notes" / "init.md").write_text("# Init\n", encoding="utf-8")
    (work / "tests").mkdir()
    (work / "tests" / "test_root.py").write_text(
        "def test_root() -> None:\n    assert True\n", encoding="utf-8"
    )

    base_time = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    _commit_at(work, "init workspace", when=base_time)
    git.run(work, "push", "-u", "origin", "main")
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


def _fake_repo(run_id: str, sha: str, jobs: tuple[Job, ...]) -> Any:
    run = Run(
        id=int(run_id),
        workflow="ci.yml",
        head_sha=sha,
        event="push",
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


def test_merge_docs_should_skip_strict_boundaries(tmp_path: Path) -> None:
    """merge_docs_should_skip skips notes/astro edits and rebuilds on site inputs."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro", "docs", "python")
    work, _store = _init_post_merge_workspace(tmp_path)
    packages = _packages.discover_packages(work)

    # Pure notes, workflow YAML, or Astro source edits do not alter the docs site.
    assert _graph.merge_docs_should_skip(work, packages, ["notes/init.md"]) is True
    assert (
        _graph.merge_docs_should_skip(work, packages, [".github/workflows/ci.yml"])
        is True
    )
    assert (
        _graph.merge_docs_should_skip(
            work, packages, ["packages/website/src/index.astro"]
        )
        is True
    )
    assert (
        _graph.merge_docs_should_skip(
            work, packages, ["notes/init.md", "packages/ext-site/src/index.astro"]
        )
        is True
    )

    # Every site-affecting surface returns False (fail open / rebuild docs).
    for rebuild_paths in (
        [],
        ["docs/index.md"],
        ["overrides/main.html"],
        ["packages/website/workshop.toml"],
        ["packages/website/CHANGELOG.md"],
        ["packages/alpha/src/alpha/mod.py"],
        ["packages/alpha/tests/test_mod.py"],
        ["packages/alpha/docs/examples/demo.py"],
        ["tests/test_root.py"],
        ["workshop.toml"],
        ["uv.lock"],
    ):
        assert _graph.merge_docs_should_skip(work, packages, rebuild_paths) is False, (
            f"expected docs rebuild for {rebuild_paths}"
        )


def test_main_push_changed_paths_walks_skip_ci_chains_and_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_main_push_changed_paths walks [skip ci] chains and fails open on edge cases."""
    work, _store = _init_post_merge_workspace(tmp_path, extensions=())
    t0 = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    sha0 = git.head_sha(work)

    # Batched landing: M1 ([skip ci] alpha), M2 ([skip ci] website), M3 (note).
    (work / "packages/alpha/src/alpha/mod.py").write_text("X = 2\n", encoding="utf-8")
    _commit_at(
        work, "feat(alpha): change mod\n\n[skip ci]", when=t0 + timedelta(minutes=1)
    )
    (work / "packages/website/src/index.astro").write_text("<h1/>\n", encoding="utf-8")
    sha2 = _commit_at(
        work, "feat(website): tweak\n\n[skip ci]", when=t0 + timedelta(minutes=2)
    )
    (work / "notes/batch.md").write_text("# Batch\n", encoding="utf-8")
    sha3 = _commit_at(work, "docs(notes): final note", when=t0 + timedelta(minutes=3))

    run = RunContext(
        forge="github", run_id="1", event="push", ref="refs/heads/main", head_sha=sha3
    )

    # GitHub push payload with before=sha2 walks back across sha2 and sha1 to sha0!
    monkeypatch.setattr(
        _legs, "event_payload", lambda: {"before": sha2, "created": False}
    )
    found = _legs._main_push_changed_paths(work, run)
    assert found is not None
    base, paths = found
    assert base == sha0
    assert set(paths) == {
        "packages/alpha/src/alpha/mod.py",
        "packages/website/src/index.astro",
        "notes/batch.md",
    }

    # GitLab CI_COMMIT_BEFORE_SHA fallback when event_payload() is None.
    monkeypatch.setattr(_legs, "event_payload", lambda: None)
    monkeypatch.setenv("CI_COMMIT_BEFORE_SHA", sha2)
    found_gl = _legs._main_push_changed_paths(work, run)
    assert found_gl is not None and found_gl[0] == sha0

    # Fail-open conditions return None.
    monkeypatch.delenv("CI_COMMIT_BEFORE_SHA", raising=False)
    assert _legs._main_push_changed_paths(work, run) is None
    monkeypatch.setattr(
        _legs, "event_payload", lambda: {"before": sha2, "created": True}
    )
    assert _legs._main_push_changed_paths(work, run) is None
    monkeypatch.setattr(_legs, "event_payload", lambda: {"before": "0" * 40})
    assert _legs._main_push_changed_paths(work, run) is None
    monkeypatch.setattr(_legs, "event_payload", lambda: {"before": sha3})
    assert _legs._main_push_changed_paths(work, run) is None
    monkeypatch.setattr(_legs, "event_payload", lambda: {"before": "f" * 40})
    assert _legs._main_push_changed_paths(work, run) is None
    dispatch_run = dataclasses.replace(run, event="workflow_dispatch")
    monkeypatch.setattr(_legs, "event_payload", lambda: {"before": sha2})
    assert _legs._main_push_changed_paths(work, dispatch_run) is None

    # Exceeding _MAX_SKIP_CI_WALK fails open to None.
    monkeypatch.setattr(_legs, "_MAX_SKIP_CI_WALK", 1)
    assert _legs._main_push_changed_paths(work, run) is None


def test_warm_cache_needed_and_has_pending_release_predicates(tmp_path: Path) -> None:
    """Verify warm-cache idle/lock triggers and release-dispatch manifest/tag checks."""
    work, _store = _init_post_merge_workspace(tmp_path, extensions=("python",))
    packages = _packages.discover_packages(work)
    base_sha = git.head_sha(work)

    # 1. Recent unrelated edit -> warm-cache skipped, no pending release.
    t_near = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    (work / "notes/near.md").write_text("# Near\n", encoding="utf-8")
    _commit_at(work, "docs(notes): near", when=t_near)
    assert _legs._warm_cache_needed(work, ("notes/near.md",), base_sha) is False
    assert (
        _legs._has_pending_release(work, packages, ("notes/near.md",), base_sha)
        is False
    )

    # 2. Lock/workflow file change triggers warm-cache immediately.
    for trigger_path in ("toolroom.lock", "uv.lock", "workshop.toml", "setup.sh"):
        assert _legs._warm_cache_needed(work, (trigger_path,), base_sha) is True

    # 3. >= 5 days gap triggers warm-cache even on a pure note edit.
    t_idle = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    (work / "notes/idle.md").write_text("# Idle\n", encoding="utf-8")
    _commit_at(work, "docs(notes): after idle week", when=t_idle)
    assert _legs._warm_cache_needed(work, ("notes/idle.md",), base_sha) is True

    # 4. Release manifest with uncut tag -> pending release True; once tagged -> False.
    m_dir = work / MANIFESTS_DIR
    m_dir.mkdir(parents=True)
    manifest = m_dir / "alpha.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": 1,
                "members": [{"dir": "alpha", "name": "demo-alpha", "version": "0.1.0"}],
            }
        ),
        encoding="utf-8",
    )
    sha_before_rel = git.head_sha(work)
    _commit_at(work, "chore(release): alpha 0.1.0", when=t_idle + timedelta(hours=1))
    # Changed manifest path always triggers release-dispatch.
    assert (
        _legs._has_pending_release(
            work, packages, (f"{MANIFESTS_DIR}/alpha.json",), sha_before_rel
        )
        is True
    )
    # Subsequent commit still triggers while receipt tag is uncut.
    sha_rel = git.head_sha(work)
    (work / "notes/after-rel.md").write_text("# After\n", encoding="utf-8")
    _commit_at(work, "docs(notes): after release", when=t_idle + timedelta(hours=2))
    assert (
        _legs._has_pending_release(work, packages, ("notes/after-rel.md",), sha_rel)
        is True
    )

    # Cutting the receipt tag allows release-dispatch to skip cleanly.
    git.run(work, "tag", "packages/alpha/v0.1.0")
    assert (
        _legs._has_pending_release(work, packages, ("notes/after-rel.md",), sha_rel)
        is False
    )

    # Corrupt manifest fails open to True.
    manifest.write_text("{not-json", encoding="utf-8")
    assert (
        _legs._has_pending_release(work, packages, ("notes/after-rel.md",), sha_rel)
        is True
    )
    manifest.unlink()

    # Legacy Release-Manifest trailer in commit range triggers release-dispatch.
    sha_before_legacy = git.head_sha(work)
    (work / "notes/legacy.md").write_text("# Legacy\n", encoding="utf-8")
    trailer = json.dumps(
        {"schema": 1, "members": [{"dir": "alpha", "version": "0.2.0"}]}
    )
    _commit_at(
        work,
        f"chore(release): legacy\n\nRelease-Manifest: {trailer}",
        when=t_idle + timedelta(hours=3),
    )
    assert (
        _legs._has_pending_release(
            work, packages, ("notes/legacy.md",), sha_before_legacy
        )
        is True
    )


def _register_extension_jobs(*ext_names: str) -> None:
    """Register declared CI jobs for *ext_names* inside a `jobs_restored()` block."""
    from livery.workshop._extensions import declaration, register_jobs

    for ext_name in ext_names:
        decl = declaration(ext_name)
        if decl is not None and decl.additions.jobs:
            register_jobs(ext_name, decl.additions.jobs)


def test_merge_destination_skips_grouping_inputs_and_build_task(tmp_path: Path) -> None:
    """Destinations group by deploy job, honor inputs, and fail open on build-task."""
    from workshop_docs_declared import jobs_restored
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro", "docs", "pages")
    register_destination_kind(
        DestinationKindSpec(
            kind="static-bucket",
            doc="bucket target",
            fields=(DestinationFieldSpec(name="bucket", types=("str",)),),
            extension="test-dest",
        )
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="r2-mock",
            kind="static-bucket",
            doc="mock bucket deploy",
            hosts=("github-actions",),
            isolated="demo._r2:deploy",
            isolated_package="demo-r2",
            extension="test-dest",
        )
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="workers-mock",
            kind="site",
            doc="mock workers deploy",
            hosts=("github-actions",),
            isolated="demo._workers:deploy",
            isolated_package="demo-workers",
            extension="test-dest",
        )
    )

    extra_toml = (
        "\n[[destinations.site]]\n"
        'name = "docs-site"\n'
        'path = "site"\n'
        'provider = "pages"\n'
        "\n[[destinations.site]]\n"
        'name = "website"\n'
        'path = "packages/website/dist"\n'
        'provider = "workers-mock"\n'
        'inputs = ["packages/*/pyproject.toml"]\n'
        "\n[[destinations.static-bucket]]\n"
        'name = "tools-site"\n'
        'path = "packages/tools-site/dist"\n'
        'provider = "r2-mock"\n'
        'bucket = "tools"\n'
        "\n[[destinations.static-bucket]]\n"
        'name = "ext-site"\n'
        'path = "packages/ext-site/dist"\n'
        'provider = "r2-mock"\n'
        'bucket = "ext"\n'
        'inputs = ["packages/alpha/src/**"]\n'
    )
    work, _store = _init_post_merge_workspace(
        tmp_path,
        extra_toml=extra_toml,
        extensions=("queue", "docs", "pages", "astro"),
    )
    packages = _packages.discover_packages(work)

    with jobs_restored():
        _register_extension_jobs("docs", "pages")

        # 1. Pure notes edit with skip_docs=True skips builds, deploys, and pages.
        skipped, docs_tied = _legs._merge_destination_skips(
            work, packages, ("notes/init.md",), skip_docs=True
        )
        assert "pages" in docs_tied
        assert {
            "pages",
            "build-website",
            "deploy-workers-mock",
            "build-tools-site",
            "build-ext-site",
            "deploy-r2-mock",
        } <= skipped

        # 2. Same notes edit with skip_docs=False keeps pages.
        skipped_keep_docs, docs_tied_false = _legs._merge_destination_skips(
            work, packages, ("notes/init.md",), skip_docs=False
        )
        assert docs_tied_false == set()
        assert "pages" not in skipped_keep_docs
        assert "deploy-r2-mock" in skipped_keep_docs

        # 3. Editing packages/alpha/pyproject.toml matches website's explicit `inputs`.
        skipped_pyproj, _ = _legs._merge_destination_skips(
            work, packages, ("packages/alpha/pyproject.toml",), skip_docs=False
        )
        assert "build-website" not in skipped_pyproj
        assert "deploy-workers-mock" not in skipped_pyproj
        assert {
            "build-tools-site",
            "build-ext-site",
            "deploy-r2-mock",
        } <= skipped_pyproj

        # 4. Editing website affects website and tools-site (via depends), so
        #    deploy-r2-mock and both R2 builds (tools-site + ext-site) must run.
        skipped_web, _ = _legs._merge_destination_skips(
            work, packages, ("packages/website/src/index.astro",), skip_docs=True
        )
        assert "build-website" not in skipped_web
        assert "deploy-workers-mock" not in skipped_web
        assert "deploy-r2-mock" not in skipped_web
        assert "build-tools-site" not in skipped_web
        assert "build-ext-site" not in skipped_web
        assert "pages" in skipped_web

        # 5. Editing alpha/mod.py matches ext-site's explicit `inputs` -> keeps R2.
        skipped_mod, _ = _legs._merge_destination_skips(
            work, packages, ("packages/alpha/src/alpha/mod.py",), skip_docs=False
        )
        assert "deploy-r2-mock" not in skipped_mod
        assert "build-ext-site" not in skipped_mod
        assert "build-tools-site" not in skipped_mod
        assert {"build-website", "deploy-workers-mock"} <= skipped_mod

    # 6. Direct _destination_affected check for build_task with vs without inputs.
    no_inputs_task = SimpleNamespace(path="dist", build_task="custom.build", inputs=())
    with_inputs_task = SimpleNamespace(
        path="dist", build_task="custom.build", inputs=("custom/**",)
    )
    assert (
        _legs._destination_affected(no_inputs_task, packages, (), ("notes/a.md",))
        is True
    )
    assert (
        _legs._destination_affected(with_inputs_task, packages, (), ("notes/a.md",))
        is False
    )
    assert (
        _legs._destination_affected(with_inputs_task, packages, (), ("custom/a.txt",))
        is True
    )
    assert (
        _legs._destination_affected(with_inputs_task, packages, (), ("uv.lock",))
        is True
    )


def test_end_to_end_main_push_notes_narrowing_fold_verdict_and_fail_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full legs -> fold -> verdict lifecycle on a notes-only main push."""
    from workshop_docs_declared import jobs_restored
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro", "docs", "pages", "python")
    extra_toml = (
        "\n[[destinations.site]]\n"
        'name = "docs-site"\n'
        'path = "site"\n'
        'provider = "pages"\n'
    )
    work, store = _init_post_merge_workspace(
        tmp_path,
        main_check="never",
        extra_toml=extra_toml,
        extensions=("queue", "docs", "pages", "astro"),
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._legs.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_tasks.state_store", lambda _r: store)

    with jobs_restored():
        _register_extension_jobs("docs", "pages")

        # Verify generated ci.yml carries skip_merge + skip_docs guards.
        rendered = generate(work)[".github/workflows/ci.yml"]
        assert "skip_merge: ${{ steps.legs.outputs.skip_merge }}" in rendered
        assert "!contains(needs.legs.outputs.skip_merge, ',pages,')" in rendered
        assert "!contains(needs.legs.outputs.skip_merge, ',govern,')" in rendered
        assert "!contains(needs.legs.outputs.skip_merge, ',warm-cache,')" in rendered
        assert "needs.legs.outputs.skip_docs != 'true'" in rendered

        before_sha = git.head_sha(work)
        (work / "notes/new-note.md").write_text("# New Note\n", encoding="utf-8")
        head_sha = _commit_at(
            work,
            "docs(notes): add new note",
            when=datetime(2026, 12, 1, 13, 0, tzinfo=UTC),
        )
        tree_id = _proved.head_tree_id(work)
        all_legs = _legs.main_expected_legs(work)

        # Stamp proved tree for HEAD (simulating PR / queue branch proof).
        assert (
            _proved.stamp_proved_tree(
                work,
                tree_id=tree_id,
                branch="docs-new-note",
                run_id="500",
                sha=head_sha,
                legs=all_legs,
                store=store,
            )
            == ""
        )

        monkeypatch.setattr(_legs, "event_payload", lambda: {"before": before_sha})
        main_run = RunContext(
            forge="github",
            run_id="501",
            event="push",
            ref="refs/heads/main",
            head_sha=head_sha,
        )
        out_file = tmp_path / "legs_main.txt"
        _matrix, planned = _legs.plan_legs(
            work, run=main_run, output=out_file, store=store
        )
        assert planned == {}
        out_lines = out_file.read_text("utf-8").splitlines()
        assert "skip_check=true" in out_lines
        assert "skip_docs=true" in out_lines
        skip_merge_line = next(
            line for line in out_lines if line.startswith("skip_merge=")
        )
        for job in ("govern", "pages", "release-dispatch", "warm-cache"):
            assert f",{job}," in skip_merge_line

        # VerifiedPlan carries skip_docs=True.
        verified, vp_why = _shard.read_verified_plan(work, "501", store=store)
        assert vp_why == ""
        assert verified is not None and verified.skip_docs is True

        # fold_run sees existing VerifiedPlan and does NOT re-run promotion.
        called_promote = False

        def _boom(*_a: Any, **_kw: Any) -> bool:
            nonlocal called_promote
            called_promote = True
            return True

        monkeypatch.setattr(
            "livery.workshop._legs.promote_main_from_proved_tree", _boom
        )
        _fold.fold_run(work, main_run)
        assert called_promote is False

        # verdict_flow passes with legs=success, check=skipped, docs=skipped...
        monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: main_run)
        repo_ok = _fake_repo(
            "501",
            head_sha,
            (
                Job(id=1, name="legs", status="completed", conclusion="success"),
                Job(id=2, name="check", status="completed", conclusion="skipped"),
                Job(id=3, name="docs", status="completed", conclusion="skipped"),
                Job(id=4, name="gate", status="running", conclusion=""),
            ),
        )
        assert (
            _ci_tasks.verdict_flow(
                repo_ok, needs=("check", "docs"), job="gate", root=work
            )
            == []
        )

        # ...and rejects when legs was skipped while skip_docs=True!
        repo_bad = _fake_repo(
            "501",
            head_sha,
            (
                Job(id=1, name="legs", status="completed", conclusion="skipped"),
                Job(id=2, name="check", status="completed", conclusion="skipped"),
                Job(id=3, name="docs", status="completed", conclusion="skipped"),
                Job(id=4, name="gate", status="running", conclusion=""),
            ),
        )
        red = _ci_tasks.verdict_flow(
            repo_bad, needs=("check", "docs"), job="gate", root=work
        )
        assert any("legs" in line for line in red)

        # Unproved tree under main-check="never" writes NarrowedPlan(tier="merge").
        (work / "notes/unproved.md").write_text("# Unproved\n", encoding="utf-8")
        sha_unproved = _commit_at(
            work,
            "docs(notes): unproved note",
            when=datetime(2026, 12, 1, 14, 0, tzinfo=UTC),
        )
        monkeypatch.setattr(_legs, "event_payload", lambda: {"before": head_sha})
        unproved_run = RunContext(
            forge="github",
            run_id="502",
            event="push",
            ref="refs/heads/main",
            head_sha=sha_unproved,
        )
        out_unproved = tmp_path / "legs_unproved.txt"
        _legs.plan_legs(work, run=unproved_run, output=out_unproved, store=store)
        assert "skip_docs=true" in out_unproved.read_text("utf-8").splitlines()
        narrowed, np_why = _shard.read_narrowed_plan(work, "502", store=store)
        assert np_why == ""
        assert narrowed is not None
        assert narrowed.tier == "merge"
        assert narrowed.skip_check is True
        assert narrowed.skip_docs is True

        # Plan write failure fails open: skip_docs becomes false and pages unskips.
        monkeypatch.setattr(
            _legs, "write_shard_plan", lambda *_a, **_kw: "simulated push error"
        )
        fail_open_run = dataclasses.replace(unproved_run, run_id="503")
        out_fail = tmp_path / "legs_fail_open.txt"
        _legs.plan_legs(work, run=fail_open_run, output=out_fail, store=store)
        fail_lines = out_fail.read_text("utf-8").splitlines()
        assert "skip_docs=false" in fail_lines
        fail_skip_merge = next(
            (line for line in fail_lines if line.startswith("skip_merge=")), ""
        )
        assert ",pages," not in fail_skip_merge
        assert ",warm-cache," in fail_skip_merge


def test_main_check_always_and_governed_path_merge_narrowing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """main-check='always' narrows docs/merge jobs; governed paths keep govern."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("astro", "docs", "pages", "python")
    work, store = _init_post_merge_workspace(
        tmp_path,
        main_check="always",
        extensions=("queue", "docs", "pages", "astro"),
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._legs.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr(_legs, "answer", lambda _r, _q: {})

    before_sha = git.head_sha(work)
    (work / "notes/always-note.md").write_text("# Always Note\n", encoding="utf-8")
    note_sha = _commit_at(
        work,
        "docs(notes): always mode note",
        when=datetime(2026, 12, 1, 13, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(_legs, "event_payload", lambda: {"before": before_sha})
    always_run = RunContext(
        forge="github",
        run_id="601",
        event="push",
        ref="refs/heads/main",
        head_sha=note_sha,
    )
    out_always = tmp_path / "always_out.txt"
    _m, planned = _legs.plan_legs(work, run=always_run, output=out_always, store=store)
    assert planned
    lines = out_always.read_text("utf-8").splitlines()
    assert "skip_check=false" in lines
    assert "skip_docs=true" in lines
    skip_merge_line = next(line for line in lines if line.startswith("skip_merge="))
    assert ",govern," in skip_merge_line
    assert ",warm-cache," in skip_merge_line
    assert ",release-dispatch," in skip_merge_line

    narrowed, why = _shard.read_narrowed_plan(work, "601", store=store)
    assert why == ""
    assert narrowed is not None
    assert narrowed.tier == "merge"
    assert narrowed.skip_check is False
    assert narrowed.skip_docs is True

    # Editing workshop.toml (governed + warm-cache path) keeps govern, warm-cache, docs.
    (work / "workshop.toml").write_text(
        (work / "workshop.toml").read_text("utf-8") + "\n# touch\n",
        encoding="utf-8",
    )
    gov_sha = _commit_at(
        work,
        "chore: touch workshop contract",
        when=datetime(2026, 12, 1, 14, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(_legs, "event_payload", lambda: {"before": note_sha})
    gov_run = RunContext(
        forge="github",
        run_id="602",
        event="push",
        ref="refs/heads/main",
        head_sha=gov_sha,
    )
    out_gov = tmp_path / "gov_out.txt"
    _legs.plan_legs(work, run=gov_run, output=out_gov, store=store)
    gov_lines = out_gov.read_text("utf-8").splitlines()
    assert "skip_docs=false" in gov_lines
    gov_skip = next((line for line in gov_lines if line.startswith("skip_merge=")), "")
    assert ",govern," not in gov_skip
    assert ",warm-cache," not in gov_skip
    assert ",release-dispatch," in gov_skip
