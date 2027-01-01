"""Tests for zero-push landing, uncut-release checks, security, and batch dispatch."""

from __future__ import annotations

import json
import subprocess
import tomllib
from collections.abc import Sequence
from pathlib import Path

import pytest

from livery.extensions.queue import (
    DEFAULT_LABEL,
    BatchMember,
    BatchState,
    FakeBatchBuilder,
    MemoryBatchStateStore,
    queue_tick,
)
from livery.extensions.queue._batched import _land_batch
from livery.extensions.queue._post_merge import (
    backfill_security_sensitive_prs,
    check_uncut_releases,
    dispatch_missed_batch_workflows,
    matches_workflow_patterns,
    parse_workflow_push_paths,
    promote_main_proved_inline,
    record_landing_traces,
)
from livery.forge import Label, Protection, RepoConfig, Run
from livery.forge.testing import FakeForge
from livery.git.testing import seeded
from livery.workshop import _proved
from livery.workshop._governance import (
    SECURITY_SENSITIVE_LABEL,
    SECURITY_WARNING_MARKER,
)
from livery.workshop._publish import format_manifest_trailer, release_manifest_path
from livery.workshop._traces import AboutRun, record_about, runs_about


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _build_git_repo(base: Path) -> None:
    origin = base / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=main")
    root = base / "ws"
    _git(base, "clone", str(origin), "ws")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    (root / "app.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: seed")
    _git(root, "push", "-u", "origin", "main")


def _init_git_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Create a bare origin + local clone with a minimal workshop.toml."""
    seeded(_build_git_repo, tmp_path)
    origin = tmp_path / "origin.git"
    root = tmp_path / "ws"
    return origin, root


def test_queue_extension_toml_has_no_push_trigger_and_grants_actions_write() -> None:
    """queue.yml drops push: [main] and grants actions: write with pull-requests."""
    toml_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "livery"
        / "extensions"
        / "queue"
        / "extension.toml"
    )
    data = tomllib.loads(toml_path.read_text("utf-8"))
    events = data["ci"]["triggers"]["queue"]["events"]
    assert "push" not in events
    assert events == ["workflow_run", "schedule", "workflow_dispatch"]
    perms = data["ci"]["hosts"]["github-actions"]["write"]["permissions"]
    assert perms["pull-requests"] == "write"
    assert perms["actions"] == "write"


def test_parse_workflow_push_paths_and_glob_matching() -> None:
    """YAML scanner parses block/flow lists, quoted ``on``, and branch filters."""
    block_yaml = """\
name: deploy-website
on:
  push:
    branches:
      - main
    paths:
      - 'packages/website/**'
      - ".github/workflows/deploy-website.yml"
      - '!packages/website/README.md'
  workflow_dispatch:
"""
    paths = parse_workflow_push_paths(block_yaml, base_branch="main")
    assert paths == (
        "packages/website/**",
        ".github/workflows/deploy-website.yml",
        "!packages/website/README.md",
    )
    assert matches_workflow_patterns("packages/website/src/index.ts", paths)
    assert matches_workflow_patterns(".github/workflows/deploy-website.yml", paths)
    assert not matches_workflow_patterns("packages/website/README.md", paths)
    assert not matches_workflow_patterns("packages/other/mod.py", paths)

    flow_yaml = """\
"on":
  push:
    branches: [main]
    paths: [".release-manifests/**", ".github/workflows/release.yml"]
"""
    assert parse_workflow_push_paths(flow_yaml, base_branch="main") == (
        ".release-manifests/**",
        ".github/workflows/release.yml",
    )

    # Workflow targeting only livery-queue/** does not match main pushes.
    queue_only_yaml = """\
on:
  push:
    branches: ['livery-queue/**']
    paths: ['packages/**']
"""
    assert parse_workflow_push_paths(queue_only_yaml, base_branch="main") == ()


def test_queue_backfills_security_sensitive_label_and_banner_without_owners(
    tmp_path: Path,
) -> None:
    """Queue idempotently backfills security:sensitive + CAUTION banner on PRs."""
    _origin, root = _init_git_repo(tmp_path)
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    repo.configure(
        RepoConfig(
            labels=(
                Label(name=DEFAULT_LABEL, color="0e8a16", description="queued"),
                Label(
                    name=SECURITY_SENSITIVE_LABEL,
                    color="b60205",
                    description="security sensitive",
                ),
            )
        )
    )
    fake.set_protection("acme", "demo", "main", Protection(required_contexts=("gate",)))
    main_sha = _git(root, "rev-parse", "HEAD")
    fake.push("acme", "demo", "main", sha=main_sha)
    fake.settle("acme", "demo", main_sha)

    # Create a PR branch touching setup.sh (privileged, even with [owners] absent!).
    _git(root, "checkout", "-b", "chore/setup-edit")
    (root / "setup.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    _git(root, "add", "setup.sh")
    _git(root, "commit", "-m", "chore: add setup.sh")
    pr_sha = _git(root, "rev-parse", "HEAD")
    _git(root, "push", "origin", "chore/setup-edit")
    _git(root, "checkout", "main")

    fake.push("acme", "demo", "chore/setup-edit", sha=pr_sha, outcome="success")
    # Keep CI pending so queue_tick evaluates and waits without merging yet.
    pr = repo.pr.open(
        "chore/setup-edit", "main", "chore: edit setup", "Hand-opened PR."
    )
    repo.pr.add_labels(pr.number, (DEFAULT_LABEL,))

    queue_tick(repo, base_branch="main", root=root)
    updated = repo.pr.get(pr.number)
    assert updated is not None
    assert SECURITY_SENSITIVE_LABEL in updated.labels
    assert SECURITY_WARNING_MARKER in updated.body
    assert "> [!CAUTION]" in updated.body
    assert "`setup.sh`" in updated.body
    assert updated.body.endswith("Hand-opened PR.")

    # Second call is a no-op (idempotent).
    assert (
        backfill_security_sensitive_prs(repo, root, (updated,), base_branch="main")
        == []
    )


def test_uncut_release_check_dispatches_once_and_respects_active_and_failed_waves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """check_uncut_releases dispatches uncut squashes and respects wave guards."""
    _origin, root = _init_git_repo(tmp_path)
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")

    # Commit a landed release squash with Changelog-At + .release-manifests/core.json.
    point = _git(root, "rev-parse", "HEAD")
    payload = {
        "schema": 1,
        "mined-at": point,
        "members": [{"dir": "core", "name": "demo-core", "version": "1.0.0"}],
    }
    manifest_rel = release_manifest_path(("core",))
    manifest_file = root / manifest_rel
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_file.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _git(root, "add", manifest_rel)
    _git(
        root,
        "commit",
        "-m",
        "chore(release): released demo-core v1.0.0",
        "-m",
        f"Changelog-At: {point}\n{format_manifest_trailer(payload)}",
    )
    _git(root, "push", "origin", "main")
    squash = _git(root, "rev-parse", "HEAD")
    fake.push("acme", "demo", "main", sha=squash)
    fake.settle("acme", "demo", squash)

    # 1. Zero active and zero failed release.yml runs -> dispatches with ref=squash!
    dispatched_calls: list[tuple[str, str, dict[str, str] | None]] = []
    orig_dispatch = repo.checks.dispatch

    def _spy_dispatch(
        workflow: str, *, ref: str, inputs: dict[str, str] | None = None
    ) -> int | None:
        dispatched_calls.append((workflow, ref, dict(inputs) if inputs else None))
        return orig_dispatch(workflow, ref=ref, inputs=inputs)

    monkeypatch.setattr(repo.checks, "dispatch", _spy_dispatch)

    lines = check_uncut_releases(repo, root, base_branch="main")
    assert any("dispatched release.yml" in line for line in lines)
    assert dispatched_calls == [("release.yml", "main", {"ref": squash})]

    # 2. While that workflow_dispatch run is in flight -> skipped (no double dispatch).
    dispatched_calls.clear()
    lines_live = check_uncut_releases(repo, root, base_branch="main")
    assert any("already" in line for line in lines_live)
    assert dispatched_calls == []

    # 3. Once that workflow_dispatch run fails at squash -> NOT retried automatically.
    fake.set_outcome("acme", "demo", squash, "failure")
    fake.settle("acme", "demo", squash)
    lines_failed = check_uncut_releases(repo, root, base_branch="main")
    assert any("not retrying automatically" in line for line in lines_failed)
    assert dispatched_calls == []

    # 4. Also verify a failed direct `push` release.yml run suppresses re-dispatch.
    push_failed = Run(
        id=8801,
        workflow=".github/workflows/release.yml",
        event="push",
        head_sha=squash,
        ref="main",
        status="completed",
        conclusion="failure",
        url="",
    )
    monkeypatch.setattr(repo.checks, "runs", lambda **_kw: (push_failed,))
    lines_push_failed = check_uncut_releases(repo, root, base_branch="main")
    assert any("8801" in line and "not retrying" in line for line in lines_push_failed)
    assert dispatched_calls == []

    # 5. Once receipt tag is cut -> completely quiet (zero forge calls needed).
    _git(root, "tag", "packages/core/v1.0.0", squash)
    _git(root, "push", "origin", "packages/core/v1.0.0")
    assert check_uncut_releases(repo, root, base_branch="main") == ()


def test_inline_promotion_and_record_about_after_landing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inline promotion promotes proved/trees and records ABOUT landing traces."""
    _origin, root = _init_git_repo(tmp_path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")

    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    tip_sha = _git(root, "rev-parse", "HEAD")
    tree_id = _git(root, "rev-parse", f"{tip_sha}:")

    # Without a ProvedTree stamp, promotion fails open cleanly.
    tree_none, msg_none = promote_main_proved_inline(
        root, base_branch="main", tip_sha=tip_sha
    )
    assert tree_none is None
    assert "no proved tree stamp" in msg_none

    # Stamp a ProvedTree for tip_sha's tree on a batch branch and verify promotion.
    assert (
        _proved.stamp_proved_tree(
            root,
            tree_id=tree_id,
            branch="livery-queue/batch-1",
            run_id="3131",
            sha=tip_sha,
            legs=("base", "test-ubuntu-latest-3.14"),
        )
        == ""
    )

    promoted_calls: list[tuple[str, tuple[str, ...]]] = []

    def _fake_promote(
        _root: Path,
        proved_tree: _proved.ProvedTree,
        *,
        expected_legs: tuple[str, ...] | list[str],
        store: object = None,
    ) -> tuple[bool, str]:
        del store
        promoted_calls.append((proved_tree.tree, tuple(expected_legs)))
        return True, ""

    monkeypatch.setattr(
        "livery.extensions.queue._post_merge.promote_proved_tree_to_main",
        _fake_promote,
    )
    proved_tree, promo_msg = promote_main_proved_inline(
        root, base_branch="main", tip_sha=tip_sha
    )
    assert proved_tree is not None
    assert proved_tree.run == "3131"
    assert "promoted" in promo_msg
    assert len(promoted_calls) == 1
    assert promoted_calls[0][0] == tree_id
    assert "base" in promoted_calls[0][1]
    assert "test-ubuntu-latest-3.14" in promoted_calls[0][1]

    # record_landing_traces links active queue run 4242 and batch run 3131 to tip_sha.
    trace_lines = record_landing_traces(
        root,
        repo,
        base_branch="main",
        landed_shas=(tip_sha,),
        proved_tree=proved_tree,
        batch_branch="livery-queue/batch-1",
    )
    assert any("4242" in line for line in trace_lines)
    assert any("3131" in line for line in trace_lines)

    caused, _why = runs_about(root, repo, tip_sha)
    recorded_ids = {item.run_id for item in caused}
    assert {"4242", "3131"} <= recorded_ids


def test_a_landed_batch_writes_all_its_trace_links_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each commit of a batch is linked to both runs; no commit, no write."""
    written: list[tuple[AboutRun, ...]] = []

    def record(_root: Path, found: Sequence[AboutRun]) -> str:
        written.append(tuple(found))
        return ""

    monkeypatch.setattr("livery.extensions.queue._post_merge.record_about_runs", record)
    repo = FakeForge().create_repo("acme", "demo")
    proved_tree = _proved.ProvedTree(
        tree="t1",
        branch="livery-queue/batch-1",
        run="31",
        sha="a" * 40,
        legs=("static",),
        when="2026-12-20T00:00:00Z",
    )
    landed = ("a" * 40, "b" * 40)
    for shas in (landed, ()):
        lines = record_landing_traces(
            tmp_path,
            repo,
            base_branch="main",
            landed_shas=shas,
            proved_tree=proved_tree,
            environ={"GITHUB_RUN_ID": "42", "GITHUB_EVENT_NAME": "workflow_run"},
        )
        assert len(lines) == 2 * len(shas)
    assert written == [
        tuple(
            link
            for sha in landed
            for link in (
                AboutRun(sha, "42", "workflow_run", "main"),
                AboutRun(sha, "31", "push", "livery-queue/batch-1"),
            )
        )
    ]


def test_multi_pr_skip_ci_batch_tip_dispatches_missed_path_workflows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-PR [skip ci] batch dispatches missed workflows and release.yml at M_i."""
    _origin, root = _init_git_repo(tmp_path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "7001")

    # Commit path-filtered workflows on main (M_0).
    wf_dir = root / ".github" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "ci.yml").write_text(
        "name: ci\non:\n  push:\n    branches: [main]\n    paths:\n      - '**'\n",
        encoding="utf-8",
    )
    (wf_dir / "queue.yml").write_text(
        "name: queue\non:\n  push:\n    branches: [main]\n    paths:\n      - '**'\n",
        encoding="utf-8",
    )
    (wf_dir / "deploy-website.yml").write_text(
        "name: deploy-website\n"
        "on:\n"
        "  push:\n"
        "    branches: [main]\n"
        "    paths:\n"
        "      - 'packages/website/**'\n"
        "  workflow_dispatch:\n",
        encoding="utf-8",
    )
    (wf_dir / "pages.yml").write_text(
        "name: pages\n"
        "on:\n"
        "  push:\n"
        "    branches: [main]\n"
        "    paths:\n"
        "      - 'docs/**'\n"
        "  workflow_dispatch:\n",
        encoding="utf-8",
    )
    (wf_dir / "release.yml").write_text(
        "name: release\n"
        "on:\n"
        "  push:\n"
        "    branches: [main]\n"
        "    paths:\n"
        "      - '.release-manifests/**'\n"
        "  workflow_dispatch:\n",
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: add workflows")
    m0 = _git(root, "rev-parse", "HEAD")

    # M_1 ([skip ci]): edits packages/website/index.ts -> deploy-website.yml missed!
    (root / "packages" / "website").mkdir(parents=True)
    (root / "packages" / "website" / "index.ts").write_text("export const v = 1;\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat(website): update\n\n[skip ci]")
    m1 = _git(root, "rev-parse", "HEAD")

    # M_2 ([skip ci]): lands a release manifest -> release.yml missed for M_2!
    payload = {
        "schema": 1,
        "mined-at": m0,
        "members": [{"dir": "core", "name": "demo-core", "version": "2.0.0"}],
    }
    rel_path = release_manifest_path(("core",))
    (root / rel_path).parent.mkdir(parents=True, exist_ok=True)
    (root / rel_path).write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(
        root,
        "commit",
        "-m",
        "chore(release): released demo-core v2.0.0",
        "-m",
        f"Changelog-At: {m0}\n{format_manifest_trailer(payload)}\n\n[skip ci]",
    )
    m2 = _git(root, "rev-parse", "HEAD")

    # M_3 (tip, NO [skip ci]): edits docs/guide.md -> pages.yml already triggered!
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "guide.md").write_text("# Guide\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "docs: add guide")
    m3 = _git(root, "rev-parse", "HEAD")
    _git(root, "push", "origin", "main")

    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    fake.push("acme", "demo", "main", sha=m3)

    dispatches: list[tuple[str, str, dict[str, str] | None]] = []
    next_id = iter([5001, 5002, 5003])

    def _fake_dispatch(
        workflow: str, *, ref: str, inputs: dict[str, str] | None = None
    ) -> int:
        dispatches.append((workflow, ref, dict(inputs) if inputs else None))
        return next(next_id)

    monkeypatch.setattr(repo.checks, "dispatch", _fake_dispatch)

    result = dispatch_missed_batch_workflows(
        repo,
        root,
        base_branch="main",
        pre_batch_base=m0,
        landed_shas=(m1, m2, m3),
    )
    assert dispatches == [
        ("deploy-website.yml", "main", None),
        ("release.yml", "main", {"ref": m2}),
    ]
    assert result == (("deploy-website.yml", 5001), ("release.yml", 5002))

    # ABOUT recorded 5001 on M_3 (batch tip) and 5002 on M_2 (release squash)!
    caused_m3, _ = runs_about(root, repo, m3)
    caused_m2, _ = runs_about(root, repo, m2)
    assert "5001" in {c.run_id for c in caused_m3}
    assert "5002" in {c.run_id for c in caused_m2}

    # Verify _land_batch passes pre_batch_base and landed_shas into housekeeping.
    captured: list[dict[str, object]] = []

    def _capture_housekeeping(
        _repo: object, _root: object, **kw: object
    ) -> tuple[str, ...]:
        captured.append(kw)
        return ()

    monkeypatch.setattr(
        "livery.extensions.queue._batched.post_land_housekeeping",
        _capture_housekeeping,
    )
    fake2 = FakeForge()
    repo2 = fake2.create_repo("acme", "demo")
    base_sha = fake2.push("acme", "demo", "main")
    fake2.settle("acme", "demo", base_sha)
    sha1 = fake2.push("acme", "demo", "feat/a")
    fake2.settle("acme", "demo", sha1)
    pr1 = repo2.pr.open("feat/a", "main", "feat: a", "body a")
    sha2 = fake2.push("acme", "demo", "feat/b")
    fake2.settle("acme", "demo", sha2)
    pr2 = repo2.pr.open("feat/b", "main", "feat: b", "body b")
    batch = BatchState(
        batch_id="b-1",
        branch="livery-queue/batch-b-1",
        base_sha=base_sha,
        tip_sha="deadbeef" * 5,
        status="running",
        members=(
            BatchMember(pr1.number, pr1.head_sha, pr1.head_branch, pr1.title, pr1.body),
            BatchMember(pr2.number, pr2.head_sha, pr2.head_branch, pr2.title, pr2.body),
        ),
        priority="normal",
        pushed=True,
    )
    actions, aborted = _land_batch(
        repo2,
        batch,
        base_branch="main",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
        label=DEFAULT_LABEL,
        urgent_label="ci:urgent",
        root=root,
    )
    assert not aborted
    assert [a.action for a in actions] == ["merged", "merged"]
    assert len(captured) == 1
    assert captured[0]["pre_batch_base"] == base_sha
    assert len(captured[0]["landed_shas"]) == 2  # type: ignore[arg-type]
    assert captured[0]["batch_branch"] == "livery-queue/batch-b-1"
    assert record_about is not None


def test_minimize_queue_dispatches_and_zero_checkout_precheck(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_queue_arm skips pending-CI Actions dispatches and precheck skips idle runs."""
    import http.server
    import os
    import shlex
    import sys
    import threading
    from dataclasses import replace

    from livery.extensions.queue._engine import QueueConfig
    from livery.extensions.queue._hooks import (
        _maybe_dispatch_queue,
        _queue_arm,
        _should_dispatch_on_arm,
        precheck_script,
    )
    from livery.forge import ForgeError

    _origin, root = _init_git_repo(tmp_path)
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )

    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    repo.configure(
        RepoConfig(
            labels=(
                Label("ci:queued", "0e8a16", "queued"),
                Label("ci:urgent", "d93f0b", "urgent"),
            )
        )
    )
    base_sha = fake.push("acme", "demo", "main")
    fake.settle("acme", "demo", base_sha)
    head_sha = fake.push("acme", "demo", "feat/one")
    pr = repo.pr.open("feat/one", "main", "feat: one", "body")

    cfg_batched = QueueConfig(forge_kind="github", mode="batched")
    cfg_serial = QueueConfig(forge_kind="github", mode="serial")
    cfg_gitlab = QueueConfig(forge_kind="gitlab", mode="batched")

    # 1. Pending CI on GitHub batched/serial (up-to-date, non-urgent): skip!
    monkeypatch.setattr(
        "livery.extensions.queue._hooks._pr_is_behind", lambda *_a, **_k: False
    )
    assert not _should_dispatch_on_arm(repo, root, pr, cfg=cfg_batched, urgent=False)
    assert not _should_dispatch_on_arm(repo, root, pr, cfg=cfg_serial, urgent=False)
    assert not _maybe_dispatch_queue(repo, root, pr, cfg=cfg_batched, urgent=False)

    # 2. Urgent, GitLab, None PR, empty head_sha, conflict, serial-behind, or
    #    ForgeError: dispatch immediately!
    assert _should_dispatch_on_arm(repo, root, None, cfg=cfg_batched, urgent=False)
    assert _should_dispatch_on_arm(
        repo, root, replace(pr, head_sha=""), cfg=cfg_batched, urgent=False
    )
    assert _should_dispatch_on_arm(repo, root, pr, cfg=cfg_gitlab, urgent=False)
    assert _should_dispatch_on_arm(repo, root, pr, cfg=cfg_batched, urgent=True)

    monkeypatch.setattr(repo.pr, "merge_hold", lambda _n: "dirty")
    assert _should_dispatch_on_arm(repo, root, pr, cfg=cfg_batched, urgent=False)

    monkeypatch.setattr(repo.pr, "merge_hold", lambda _n: "behind")
    assert _should_dispatch_on_arm(repo, root, pr, cfg=cfg_serial, urgent=False)

    monkeypatch.setattr(repo.pr, "merge_hold", lambda _n: "")
    monkeypatch.setattr(
        "livery.extensions.queue._hooks._pr_is_behind", lambda *_a, **_k: True
    )
    assert _should_dispatch_on_arm(repo, root, pr, cfg=cfg_serial, urgent=False)

    monkeypatch.setattr(
        repo.pr,
        "merge_hold",
        lambda _n: (_ for _ in ()).throw(ForgeError("transient")),
    )
    assert _should_dispatch_on_arm(repo, root, pr, cfg=cfg_batched, urgent=False)

    # 3. _queue_arm tolerates repo.pr.get raising ForgeError (dispatches safely).
    dispatched: list[tuple[str, str]] = []
    monkeypatch.setattr(
        repo.pr,
        "get",
        lambda _n: (_ for _ in ()).throw(ForgeError("lookup failed")),
    )

    def _rec_dispatch(wf: str, *, ref: str = "", inputs: object = None) -> int:
        del inputs
        dispatched.append((wf, ref))
        return 1

    monkeypatch.setattr(repo.checks, "dispatch", _rec_dispatch)
    _queue_arm(repo, root, pr.number, title="t", message="m")
    assert dispatched == [("queue.yml", "main")]

    # Once CI settles green, _should_dispatch_on_arm is True.
    fake.settle("acme", "demo", head_sha)
    monkeypatch.undo()

    # 4. precheck_script: empty on GitLab, compiled shell command on Actions hosts.
    assert precheck_script(root, "gitlab-ci") == ""
    assert precheck_script(None, "github-actions").startswith("python3 -I -c ")
    script = precheck_script(root, "github-actions")

    # End-to-end execution of precheck_script against a bare git repo + local HTTP API.
    bare = tmp_path / "acme" / "demo.git"
    bare.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(bare)],
        check=True,
        capture_output=True,
    )

    api_payload: list[object] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/api/repos/acme/demo/pulls"):
                body = json.dumps(api_payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(500)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        argv = [sys.executable, *shlex.split(script)[1:]]
        out_file = tmp_path / "gh_out.txt"
        base_env = {
            **os.environ,
            "GITHUB_OUTPUT": str(out_file),
            "FORGE_TOKEN": "tok",
            "GITHUB_SERVER_URL": tmp_path.as_uri(),
            "GITHUB_API_URL": f"http://127.0.0.1:{port}/api",
            "GITHUB_REPOSITORY": "acme/demo",
        }

        # (a) workflow_dispatch -> active=true immediately.
        out_file.write_text("", encoding="utf-8")
        subprocess.run(
            argv,
            env={**base_env, "GITHUB_EVENT_NAME": "workflow_dispatch"},
            check=True,
        )
        assert out_file.read_text("utf-8").strip() == "active=true"

        # (b) schedule with 0 queued PRs and 0 livery-queue/* branches -> active=false!
        api_payload = [{"number": 1, "labels": [{"name": "documentation"}]}]
        out_file.write_text("", encoding="utf-8")
        subprocess.run(
            argv,
            env={**base_env, "GITHUB_EVENT_NAME": "schedule"},
            check=True,
        )
        assert out_file.read_text("utf-8").strip() == "active=false"

        # (c) schedule with an open ci:queued PR -> active=true!
        api_payload = [{"number": 2, "labels": [{"name": "ci:queued"}]}]
        out_file.write_text("", encoding="utf-8")
        subprocess.run(
            argv,
            env={**base_env, "GITHUB_EVENT_NAME": "schedule"},
            check=True,
        )
        assert out_file.read_text("utf-8").strip() == "active=true"

        # (d) 0 queued PRs, but active refs/heads/livery-queue/batch-1 -> active=true!
        api_payload = []
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "push",
                str(bare),
                "HEAD:refs/heads/livery-queue/b1",
            ],
            check=True,
            capture_output=True,
        )
        out_file.write_text("", encoding="utf-8")
        subprocess.run(
            argv,
            env={**base_env, "GITHUB_EVENT_NAME": "workflow_run"},
            check=True,
        )
        assert out_file.read_text("utf-8").strip() == "active=true"
    finally:
        server.shutdown()
