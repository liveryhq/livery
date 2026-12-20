"""Edge-path unit tests for livery.extensions.queue._post_merge and engine hooks."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.extensions.queue._engine import (
    _time_sort_key,
    _try_serial_proved_tree_merge,
    read_queue_config,
)
from livery.extensions.queue._hooks import _queue_arm, _queue_verdict
from livery.extensions.queue._post_merge import (
    _active_queue_run,
    _committed_workflow_files,
    _glob_to_regex,
    _has_origin_remote,
    _member_path,
    _recent_release_candidate_shas,
    _strip_yaml_comment,
    backfill_security_sensitive_prs,
    check_uncut_releases,
    dispatch_missed_batch_workflows,
    matches_workflow_patterns,
    parse_workflow_push_paths,
    post_land_housekeeping,
    promote_main_proved_inline,
    record_landing_traces,
)
from livery.footman import Failed
from livery.forge import ForgeError, PullRequest, Run, Unsupported
from livery.forge.testing import FakeForge
from livery.workshop import ProvedTree
from livery.workshop._publish import format_manifest_trailer, release_manifest_path


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _init_repo_no_remote(tmp_path: Path) -> Path:
    root = tmp_path / "local"
    root.mkdir()
    _git(root, "init", "--initial-branch=main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: init")
    return root


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    origin.mkdir(parents=True)
    _git(origin, "init", "--bare", "--initial-branch=main")
    root = tmp_path / "ws"
    _git(tmp_path, "clone", str(origin), "ws")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: init")
    _git(root, "push", "-u", "origin", "main")
    return origin, root


def test_yaml_glob_and_helper_edges(tmp_path: Path) -> None:
    """YAML comment stripping, empty lists, globs, and remote/member helpers."""
    root = _init_repo_no_remote(tmp_path)
    assert not _has_origin_remote(root)
    assert _member_path(root, "packages/core") == "packages/core"
    assert _member_path(root, "core") == "packages/core"

    assert _strip_yaml_comment("key: 'a # b' # trailing") == "key: 'a # b' "
    assert _strip_yaml_comment('key: "a # b" # trailing') == 'key: "a # b" '
    assert _strip_yaml_comment("# full comment") == ""

    assert _glob_to_regex("**/foo/**/bar?/*.py").match("a/b/foo/c/bara/x.py")
    assert _glob_to_regex("docs/**").match("docs/a/b.md")
    assert _glob_to_regex("docs**").match("docs/a.md")
    assert not matches_workflow_patterns("", ("**",))
    assert not matches_workflow_patterns("a.py", ())
    assert not matches_workflow_patterns("a.py", ("   ", "!"))

    assert parse_workflow_push_paths("name: ci\njobs: {}\n") == ()
    assert parse_workflow_push_paths("on:\njobs: {}\n") == ()
    assert parse_workflow_push_paths("on:\n  workflow_dispatch:\n") == ()
    assert parse_workflow_push_paths("on:\n  push:\n  workflow_dispatch:\n") == ()
    assert (
        parse_workflow_push_paths(
            "# top comment\non:\n  push:\n    tags: [v1]\n"
            "    branches: []\n    paths: []\n"
        )
        == ()
    )
    assert _active_queue_run({}) == ("", "")
    assert _active_queue_run({"CI_PIPELINE_ID": "99", "CI_PIPELINE_SOURCE": "api"}) == (
        "99",
        "api",
    )


def test_backfill_security_sensitive_edge_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backfill skips forks/non-checkouts, fetches remote refs, and swallows errors."""
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    assert backfill_security_sensitive_prs(repo, None, (), base_branch="main") == []

    root = _init_repo_no_remote(tmp_path)
    fork_pr = PullRequest(
        number=1,
        title="t",
        body="b",
        state="open",
        merged=False,
        head_sha="a" * 40,
        head_branch="feat",
        base_branch="main",
        labels=(),
        author="ext",
        url="",
        is_fork=True,
    )
    assert (
        backfill_security_sensitive_prs(repo, root, (fork_pr,), base_branch="main")
        == []
    )
    assert (
        backfill_security_sensitive_prs(
            repo,
            root,
            (
                PullRequest(
                    number=2,
                    title="t",
                    body="b",
                    state="open",
                    merged=False,
                    head_sha="deadbeef" * 5,
                    head_branch="feat",
                    base_branch="main",
                    labels=(),
                    author="dev",
                    url="",
                    is_fork=False,
                ),
            ),
            base_branch="nonexistent-base",
        )
        == []
    )

    # Origin remote fetch path when local head_sha is absent + diff error.
    _origin, ws = _init_repo_with_origin(tmp_path / "with_origin")
    _git(ws, "checkout", "-b", "feat/remote-sec")
    (ws / "setup.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    _git(ws, "add", "setup.sh")
    _git(ws, "commit", "-m", "chore: setup")
    remote_sha = _git(ws, "rev-parse", "HEAD")
    _git(ws, "push", "origin", "feat/remote-sec")
    _git(ws, "checkout", "main")
    _git(ws, "branch", "-D", "feat/remote-sec")

    remote_pr = PullRequest(
        number=3,
        title="t",
        body="body",
        state="open",
        merged=False,
        head_sha="0" * 40,  # forces remote fetch via pr.head_branch!
        head_branch="feat/remote-sec",
        base_branch="main",
        labels=(),
        author="dev",
        url="",
        is_fork=False,
    )
    monkeypatch.setattr(repo.pr, "head_ref", lambda _n: "")
    monkeypatch.setattr(
        repo.pr,
        "add_labels",
        lambda *_a, **_k: (_ for _ in ()).throw(Unsupported("no labels")),
    )
    monkeypatch.setattr(
        repo.pr,
        "update_body",
        lambda *_a, **_k: (_ for _ in ()).throw(ForgeError("boom")),
    )
    assert (
        backfill_security_sensitive_prs(repo, ws, (remote_pr,), base_branch="main")
        == []
    )
    assert remote_sha

    # explain_privileged_diff raising Failed is absorbed cleanly.
    monkeypatch.setattr(
        "livery.extensions.queue._post_merge.explain_privileged_diff",
        lambda *_a, **_k: (_ for _ in ()).throw(Failed("bad diff")),
    )
    assert (
        backfill_security_sensitive_prs(repo, ws, (remote_pr,), base_branch="main")
        == []
    )


def test_uncut_releases_promotion_traces_and_housekeeping_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uncut release dispatch failures, promotion refusals, and trace fallbacks."""
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    assert check_uncut_releases(repo, None, base_branch="main") == ()
    assert post_land_housekeeping(repo, None, base_branch="main") == ()

    root = _init_repo_no_remote(tmp_path)
    assert check_uncut_releases(repo, root, base_branch="main") == ()
    assert _recent_release_candidate_shas(root, "no-such-ref") == []
    assert _committed_workflow_files(root, "HEAD") == ()

    # Commit a manifest file WITHOUT Changelog-At trailer (skipped), then one WITH it.
    base_sha = _git(root, "rev-parse", "HEAD")
    payload = {
        "schema": 1,
        "mined-at": base_sha,
        "members": [{"dir": "core", "name": "demo-core", "version": "1.0.0"}],
    }
    rel = release_manifest_path(("core",))
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text("not-json\n", encoding="utf-8")
    _git(root, "add", rel)
    _git(root, "commit", "-m", "chore: non-release manifest edit")

    (root / rel).write_text("not-json\n", encoding="utf-8")
    _git(
        root,
        "commit",
        "--allow-empty",
        "-m",
        "chore: invalid manifest",
        "-m",
        f"Changelog-At: {base_sha}",
    )

    (root / rel).write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _git(root, "add", rel)
    _git(
        root,
        "commit",
        "-m",
        "chore(release): released demo-core v1.0.0",
        "-m",
        f"Changelog-At: {base_sha}\n{format_manifest_trailer(payload)}",
    )
    monkeypatch.setattr(
        repo.checks,
        "runs",
        lambda **_k: (_ for _ in ()).throw(ForgeError("runs down")),
    )
    monkeypatch.setattr(
        repo.checks,
        "dispatch",
        lambda *_a, **_k: (_ for _ in ()).throw(ForgeError("dispatch down")),
    )
    lines = check_uncut_releases(repo, root, base_branch="main", fetch=False)
    assert any("failed to dispatch release.yml" in line for line in lines)

    # git.tags raising GitError returns ().
    monkeypatch.setattr(
        "livery.git.tags",
        lambda *_a, **_k: (_ for _ in ()).throw(git.GitError("no tags")),
    )
    assert check_uncut_releases(repo, root, base_branch="main", fetch=False) == ()
    monkeypatch.undo()

    # Promotion edge paths: missing tree id, read why error, and skipped promotion.
    t0, m0 = promote_main_proved_inline(root, base_branch="no-such-branch")
    assert t0 is None and "could not resolve git tree id" in m0

    monkeypatch.setattr(
        "livery.extensions.queue._post_merge.read_proved_tree",
        lambda *_a, **_k: (None, "corrupt stamp"),
    )
    t1, m1 = promote_main_proved_inline(root, base_branch="main")
    assert t1 is None and "corrupt stamp" in m1

    sample_tree = ProvedTree(
        tree="a" * 40,
        branch="livery-queue/batch-1",
        run="55",
        sha=base_sha,
        legs=("static",),
    )
    monkeypatch.setattr(
        "livery.extensions.queue._post_merge.read_proved_tree",
        lambda *_a, **_k: (sample_tree, ""),
    )
    monkeypatch.setattr(
        "livery.extensions.queue._post_merge.promote_proved_tree_to_main",
        lambda *_a, **_k: (False, "missing leg"),
    )
    t2, m2 = promote_main_proved_inline(root, base_branch="main")
    assert t2 == sample_tree and "promotion skipped (missing leg)" in m2

    monkeypatch.setattr(
        "livery.extensions.queue._post_merge.state_store",
        lambda *_a, **_k: (_ for _ in ()).throw(git.GitError("store err")),
    )
    t3, m3 = promote_main_proved_inline(root, base_branch="main")
    assert t3 is None and "promotion failed" in m3

    # record_landing_traces empty shas + fallback batch_tip_sha lookup + ForgeError.
    assert record_landing_traces(root, repo, base_branch="main", landed_shas=()) == ()
    monkeypatch.setattr(
        "livery.extensions.queue._post_merge.record_about",
        lambda *_a, **_k: "",
    )
    monkeypatch.setattr(
        repo.checks,
        "runs",
        lambda **_k: (_ for _ in ()).throw(ForgeError("runs err")),
    )
    assert (
        record_landing_traces(
            root,
            repo,
            base_branch="main",
            landed_shas=(base_sha,),
            batch_pushed=True,
            batch_tip_sha=base_sha,
            environ={},
        )
        == ()
    )

    monkeypatch.setattr(
        repo.checks,
        "runs",
        lambda **_k: (
            Run(
                id=777,
                workflow="ci.yml",
                event="push",
                head_sha=base_sha,
                ref="livery-queue/batch-1",
                status="completed",
                conclusion="success",
                url="",
            ),
        ),
    )
    tr = record_landing_traces(
        root,
        repo,
        base_branch="main",
        landed_shas=(base_sha,),
        batch_pushed=True,
        batch_tip_sha=base_sha,
        environ={"CI_PIPELINE_ID": "888", "CI_PIPELINE_SOURCE": "schedule"},
    )
    assert any("888" in line for line in tr)
    assert any("777" in line for line in tr)

    # dispatch_missed_batch_workflows guard clauses.
    assert (
        dispatch_missed_batch_workflows(
            repo,
            root,
            base_branch="main",
            pre_batch_base=base_sha,
            landed_shas=(base_sha,),
        )
        == ()
    )
    assert (
        dispatch_missed_batch_workflows(
            repo,
            root,
            base_branch="main",
            pre_batch_base="bad-ref",
            landed_shas=(base_sha, base_sha),
        )
        == ()
    )
    # Empty intermediate diff returns ().
    assert (
        dispatch_missed_batch_workflows(
            repo,
            root,
            base_branch="main",
            pre_batch_base=base_sha,
            landed_shas=(base_sha, _git(root, "rev-parse", "HEAD")),
        )
        == ()
    )

    # post_land_housekeeping prints summary lines.
    monkeypatch.setattr(
        "livery.extensions.queue._post_merge.promote_main_proved_inline",
        lambda *_a, **_k: (sample_tree, "promoted batch to main"),
    )
    monkeypatch.setattr(
        "livery.extensions.queue._post_merge.dispatch_missed_batch_workflows",
        lambda *_a, **_k: (("pages.yml", 901),),
    )
    hk = post_land_housekeeping(
        repo,
        root,
        base_branch="main",
        pre_batch_base=base_sha,
        landed_shas=(base_sha, _git(root, "rev-parse", "HEAD")),
        environ={},
    )
    assert any("batch-tip: dispatched pages.yml" in line for line in hk)


def test_engine_and_hooks_small_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _time_sort_key, urgent-label config, fast-merge guards, and hooks."""
    assert _time_sort_key("") == (2, 0.0, "")
    assert _time_sort_key("not-a-timestamp") == (1, 0.0, "not-a-timestamp")
    assert _time_sort_key("2026-12-20T00:00:00")[0] == 0

    ws = tmp_path / "cfg_ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[queue]\nurgent-label = "ci:hotfix"\n',
        encoding="utf-8",
    )
    cfg = read_queue_config(ws)
    assert cfg.urgent_label == "ci:hotfix"

    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    pr = PullRequest(
        number=1,
        title="t",
        body="b",
        state="open",
        merged=False,
        head_sha="a" * 40,
        head_branch="feat",
        base_branch="main",
        labels=("ci:queued",),
        author="dev",
        url="",
        is_fork=False,
    )
    assert (
        _try_serial_proved_tree_merge(
            repo,
            pr,
            label="ci:queued",
            urgent_label="ci:urgent",
            required_context="gate",
            forge_kind="github",
            root=ws,
            flaky_lookup=None,
            builder=None,
            tree_proved=None,
            hold_state="",
            hold_raw="",
            verdict=None,  # type: ignore[arg-type]
        )
        is None
    )
    assert (
        _try_serial_proved_tree_merge(
            repo,
            pr,
            label="ci:queued",
            urgent_label="ci:urgent",
            required_context="gate",
            forge_kind="github",
            root=ws,
            flaky_lookup=None,
            builder=None,
            tree_proved=lambda _t: True,
            hold_state="",
            hold_raw="",
            verdict=None,  # type: ignore[arg-type]
        )
        is None
    )

    # _queue_arm raises Failed when add_labels fails (e.g. unconfigured label).
    with pytest.raises(Failed, match=r"workflow\.configure"):
        _queue_arm(repo, ws, 99, title="t", message="m")

    # _queue_verdict returns None when queue_status returns no matching entry.
    monkeypatch.setattr(
        "livery.extensions.queue._hooks.queue_status",
        lambda *_a, **_k: (),
    )
    assert _queue_verdict(repo, ws, pr) is None

    # BatchState / BatchQueueState / GitBatchStateStore small guards.
    from livery.extensions.queue import (
        BatchQueueState,
        BatchState,
        GitBatchStateStore,
    )
    from livery.extensions.queue._batch import RedTreeRecord

    bs = BatchState(
        batch_id="b1",
        branch="livery-queue/batch-b1",
        base_sha="a" * 40,
        tip_sha="b" * 40,
        status="running",
        members=(),
        every_runner=True,
        pushed=False,
    )
    d = bs.to_dict()
    assert d["every_runner"] is True and d["pushed"] is False
    bqs = BatchQueueState()
    assert bqs.with_red_tree(RedTreeRecord(tree="", detail="x")) is bqs
    assert bqs.red_tree_for("") is None
    monkeypatch.setattr(
        "livery.git.remote_snapshot",
        lambda *_a, **_k: (_ for _ in ()).throw(git.GitError("offline")),
    )
    assert GitBatchStateStore(ws).read() == BatchQueueState()
