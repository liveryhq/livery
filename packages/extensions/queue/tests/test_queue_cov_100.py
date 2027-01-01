"""Targeted coverage completion tests for ``livery.extensions.queue``."""

from __future__ import annotations

import contextlib
import json
import runpy
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from livery import git
from livery.extensions.queue import (
    DEFAULT_LABEL,
    DEFAULT_REQUIRED_CONTEXT,
    DEFAULT_URGENT_LABEL,
    QueueConfig,
    queue_status,
    queue_tick,
)
from livery.extensions.queue import _batch as queue_batch
from livery.extensions.queue import _batched as queue_batched
from livery.extensions.queue import _engine as queue_engine
from livery.extensions.queue import _entry as queue_entry
from livery.extensions.queue import _hooks as queue_hooks
from livery.extensions.queue import _post_merge as queue_post_merge
from livery.extensions.queue import _tasks as queue_tasks
from livery.extensions.queue._batch import (
    BatchMember,
    BatchQueueState,
    BatchState,
    ConflictResult,
    FakeBatchBuilder,
    GitBatchBuilder,
    GitBatchStateStore,
    MemoryBatchStateStore,
    RedTreeRecord,
    SynthesizedBatch,
)
from livery.footman import Failed
from livery.footman import Result as FootmanResult
from livery.forge import (
    CombinedStatus,
    ForgeError,
    Job,
    Label,
    Protection,
    PullRequest,
    RepoConfig,
    Repository,
    Run,
)
from livery.forge.testing import FakeForge
from livery.git.testing import seeded
from livery.workshop import (
    SECURITY_SENSITIVE_LABEL,
    SECURITY_WARNING_MARKER,
    ProvedTree,
    format_manifest_trailer,
    release_manifest_path,
)
from livery.workshop._traces import Caused


def _patch(obj: object, name: str, value: object) -> None:
    """Dynamically patch a fake method cleanly under strict typecheckers."""
    setattr(obj, name, value)


def _setup_repo() -> tuple[FakeForge, Repository]:
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")
    repo.configure(
        RepoConfig(
            labels=(
                Label(name=DEFAULT_LABEL, color="0e8a16", description="queued"),
                Label(name=DEFAULT_URGENT_LABEL, color="d93f0b", description="urgent"),
                Label(
                    name=SECURITY_SENSITIVE_LABEL,
                    color="b60205",
                    description="security",
                ),
            )
        )
    )
    return fake, repo


def _open_pr(
    fake: FakeForge,
    repo: Repository,
    branch: str,
    *,
    title: str = "",
    body: str = "",
    base: str = "main",
    outcome: Literal["success", "failure", "hang"] = "success",
    settle: bool = True,
    queued: bool = True,
    label: str = DEFAULT_LABEL,
    is_fork: bool = False,
) -> PullRequest:
    head_repo = "fork-owner" if is_fork else ""
    if head_repo:
        if (head_repo, "demo") not in fake._repos:
            fake.fork_repo("acme", "demo", into=head_repo)
        sha = fake.push(head_repo, "demo", branch, outcome=outcome)
        if settle:
            fake.settle(head_repo, "demo", sha)
    else:
        sha = fake.push("acme", "demo", branch, outcome=outcome)
        if settle:
            fake.settle("acme", "demo", sha)
    pr = repo.pr.open(
        branch,
        base,
        title or f"feat: {branch}",
        body,
        head_repo=head_repo,
    )
    if head_repo and settle:
        fake.settle("acme", "demo", pr.head_sha)
    if queued:
        repo.pr.add_labels(pr.number, (label,))
    found = repo.pr.get(pr.number)
    assert found is not None
    return found


def _build_git_repo(base: Path, *, with_contract: bool = True) -> None:
    base.mkdir(parents=True, exist_ok=True)
    git.run(base, "init", "--initial-branch=main")
    git.run(base, "config", "user.name", "Test")
    git.run(base, "config", "user.email", "test@example.invalid")
    git.run(base, "config", "commit.gpgsign", "false")
    if with_contract:
        (base / "workshop.toml").write_text(
            '[workspace]\nname = "demo"\nextensions = []\n\n'
            '[forge]\nkind = "github"\nowner = "acme"\n\n'
            '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n',
            encoding="utf-8",
        )
    else:
        (base / "README.md").write_text("demo\n", encoding="utf-8")
    git.run(base, "add", "-A")
    git.run(base, "commit", "-m", "chore: init")


def _init_git_repo(root: Path, *, with_contract: bool = True) -> Path:
    seeded(_build_git_repo, root, with_contract=with_contract)
    return root


def _build_origin_and_clone(base: Path, name: str = "ws") -> None:
    origin = base / f"{name}-origin.git"
    origin.mkdir(parents=True, exist_ok=True)
    git.run(origin, "init", "--bare", "--initial-branch=main")
    clone = base / name
    git.run(base, "clone", str(origin), name)
    git.run(clone, "config", "user.name", "Test")
    git.run(clone, "config", "user.email", "test@example.invalid")
    git.run(clone, "config", "commit.gpgsign", "false")
    (clone / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    git.run(clone, "add", "-A")
    git.run(clone, "commit", "-m", "chore: init")
    git.run(clone, "push", "-u", "origin", "main")


def _init_origin_and_clone(tmp_path: Path, name: str = "ws") -> tuple[Path, Path]:
    seeded(_build_origin_and_clone, tmp_path, name=name)
    origin = tmp_path / f"{name}-origin.git"
    clone = tmp_path / name
    return origin, clone


def test_tasks_hooks_and_entry_remaining_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake, repo = _setup_repo()
    del fake

    # _tasks._watch_loop with max_ticks=0 exits while condition directly.
    queue_tasks._watch_loop(
        repo,
        QueueConfig(),
        base_branch="main",
        interval=1,
        max_ticks=0,
    )

    # _hooks._queue_arm when repo.pr.get returns None (94->96).
    root = _init_git_repo(tmp_path / "arm-ws")
    monkeypatch.setattr(repo.pr, "add_labels", lambda _num, _labels: None)
    monkeypatch.setattr(repo.pr, "get", lambda _num: None)
    dispatched: list[tuple[str, str]] = []

    def _record_dispatch(
        wf: str, *, ref: str = "", inputs: Mapping[str, str] | None = None
    ) -> int:
        del inputs
        dispatched.append((wf, ref))
        return 1

    monkeypatch.setattr(repo.checks, "dispatch", _record_dispatch)
    queue_hooks._queue_arm(repo, root, 404, title="t", message="m")
    assert dispatched == [("queue.yml", "main")]

    # _entry.run_queue_tick printing check_uncut_releases lines (line 200).
    monkeypatch.setattr(
        queue_entry,
        "_isolated_context",
        lambda _root, *, environ=None: (_setup_repo()[0], repo, QueueConfig()),
    )
    monkeypatch.setattr(
        queue_entry,
        "check_uncut_releases",
        lambda _repo, _root, *, base_branch, fetch=True: ("  release: uncut warning",),
    )
    queue_entry.run_queue_tick(root, base_branch="main")
    assert "release: uncut warning" in capsys.readouterr().out

    # _entry.__main__ guard (line 287).
    missing_dir = tmp_path / "no-such-workspace"
    monkeypatch.setattr(sys, "argv", ["_entry", "--root", str(missing_dir)])
    monkeypatch.delitem(sys.modules, "livery.extensions.queue._entry", raising=False)
    with pytest.raises(SystemExit) as exc_info:
        runpy.run_module("livery.extensions.queue._entry", run_name="__main__")
    assert exc_info.value.code == 1


def test_engine_remaining_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # parse_queue_config with [ci] lacking non-empty required-context (302->304).
    cfg = queue_engine.parse_queue_config({"ci": {}})
    assert cfg.required_context == DEFAULT_REQUIRED_CONTEXT

    # _make_tree_proved empty tree_id (410).
    pred = queue_engine._make_tree_proved(None, lambda _t: True)
    assert not pred("")

    # _review_hold with block_on_rejected=True and required_approvals=0 (775->784).
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "feat-1")
    fake.set_protection(
        "acme",
        "demo",
        "main",
        Protection(required_approvals=0, block_on_rejected=True),
    )
    assert queue_engine._review_hold(repo, pr1, hold_state="", hold_raw="") == ""
    fake.set_protection("acme", "demo", "main", Protection())

    # _try_serial_proved_tree_merge when branch_sha is empty (964).
    verdict_ok = queue_engine._CheckVerdict(state="green", detail="")
    monkeypatch.setattr(repo, "branch_sha", lambda _b: "")
    assert (
        queue_engine._try_serial_proved_tree_merge(
            repo,
            pr1,
            label=DEFAULT_LABEL,
            urgent_label=DEFAULT_URGENT_LABEL,
            required_context=DEFAULT_REQUIRED_CONTEXT,
            forge_kind="github",
            root=None,
            flaky_lookup=None,
            builder=FakeBatchBuilder(),
            tree_proved=lambda _t: True,
            hold_state="",
            hold_raw="",
            verdict=verdict_ok,
        )
        is None
    )
    monkeypatch.undo()

    # _try_serial_proved_tree_merge when synthesized.members is empty (993).
    fake_empty, repo_empty = _setup_repo()
    pr_e = _open_pr(fake_empty, repo_empty, "feat-e")

    class _EmptyMembersBuilder(FakeBatchBuilder):
        def synthesize(
            self,
            base_sha: str,
            members: Sequence[BatchMember],
            *,
            base_branch: str = "main",
            head_ref: object = None,
            main_sha: str = "",
            main_branch: str = "main",
            upstream_members: Sequence[int] = (),
        ) -> SynthesizedBatch:
            del members, base_branch, head_ref, main_sha, main_branch, upstream_members
            return SynthesizedBatch(
                "id0", "livery-queue/batch-id0", base_sha, "tip", ()
            )

    assert (
        queue_engine._try_serial_proved_tree_merge(
            repo_empty,
            pr_e,
            label=DEFAULT_LABEL,
            urgent_label=DEFAULT_URGENT_LABEL,
            required_context=DEFAULT_REQUIRED_CONTEXT,
            forge_kind="github",
            root=None,
            flaky_lookup=None,
            builder=_EmptyMembersBuilder(),
            tree_proved=lambda _t: True,
            hold_state="",
            hold_raw="",
            verdict=verdict_ok,
        )
        is None
    )

    # _try_serial_proved_tree_merge with root=None and verdict.note (1020->1029, 1031).
    fake_note, repo_note = _setup_repo()
    pr_n = _open_pr(fake_note, repo_note, "feat-note")
    fast_res = queue_engine._try_serial_proved_tree_merge(
        repo_note,
        pr_n,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="github",
        root=None,
        flaky_lookup=None,
        builder=FakeBatchBuilder(),
        tree_proved=lambda _t: True,
        hold_state="",
        hold_raw="",
        verdict=queue_engine._CheckVerdict(
            state="green", detail="", note="docs.yml (failure)"
        ),
    )
    assert fast_res is not None
    assert "docs.yml (failure)" in fast_res[0].detail

    # _evaluate_serial_pr behind + has_proved_lookup + pending CI (1091->1109).
    fake_b, repo_b = _setup_repo()
    _open_pr(fake_b, repo_b, "feat-behind", settle=False)
    fake_b.push("acme", "demo", "main")
    res_behind = queue_tick(
        repo_b,
        builder=FakeBatchBuilder(),
        tree_proved=lambda _t: True,
    )
    assert res_behind.actions[0].action == "updated"

    # _evaluate_serial_pr pending CI + proved tree fast-path merge (1184).
    fake_p, repo_p = _setup_repo()
    _open_pr(fake_p, repo_p, "feat-pending-proved", settle=False)
    res_pending_proved = queue_tick(
        repo_p,
        builder=FakeBatchBuilder(),
        tree_proved=lambda _t: True,
    )
    assert res_pending_proved.actions[0].action == "merged"

    # queue_tick check_releases=True printing line (1334).
    _fake_rel, repo_rel = _setup_repo()
    monkeypatch.setattr(
        queue_engine,
        "check_uncut_releases",
        lambda _repo, _root, *, base_branch, fetch=True: ("  release: tick notice",),
    )
    queue_tick(repo_rel, root=tmp_path, check_releases=True)
    assert "release: tick notice" in capsys.readouterr().out
    monkeypatch.setattr(
        queue_engine,
        "check_uncut_releases",
        queue_post_merge.check_uncut_releases,
    )

    # _handle_merge_refusal classified.state == "conflict" via hold="dirty" (1444).
    fake_c, repo_c = _setup_repo()
    pr_c = _open_pr(fake_c, repo_c, "feat-c")
    monkeypatch.setattr(repo_c.pr, "merge_hold", lambda _n: "dirty")
    evicted_c = queue_engine._handle_merge_refusal(
        repo_c,
        pr_c,
        ForgeError("Merge blocked", status=405),
        label=DEFAULT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="github",
    )
    assert evicted_c.action == "evicted-conflict"

    # _handle_merge_refusal classified.state == "checks-red" + non-red (1463->1473).
    fake_r, repo_r = _setup_repo()
    pr_r = _open_pr(fake_r, repo_r, "feat-r", settle=True)
    monkeypatch.setattr(
        repo_r.checks,
        "status",
        lambda _sha: CombinedStatus(state="failure", contexts=1),
    )
    evicted_r = queue_engine._handle_merge_refusal(
        repo_r,
        pr_r,
        ForgeError("Not all required status checks successful", status=405),
        label=DEFAULT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="gitea",
    )
    assert evicted_r.action == "evicted-red"

    # queue_status when PR is in active batch and state is "waiting" (1624->1626).
    fake_s, repo_s = _setup_repo()
    pr_s = _open_pr(fake_s, repo_s, "feat-s", settle=False)
    slot = BatchState(
        batch_id="b123",
        branch="livery-queue/batch-b123",
        base_sha="base0",
        tip_sha="tip0",
        status="running",
        members=(
            BatchMember(
                number=pr_s.number,
                head_sha=pr_s.head_sha,
                branch="feat-s",
                title="feat: s",
            ),
        ),
        pushed=False,
    )
    store = MemoryBatchStateStore(BatchQueueState(slots=(slot,)))
    entries = queue_status(repo_s, state_store=store)
    assert entries[0].state == "waiting"
    assert "b123" in entries[0].detail


def test_post_merge_security_and_release_remaining_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _origin, root = _init_origin_and_clone(tmp_path, "sec-ws")
    fake, repo = _setup_repo()
    pr_a = _open_pr(fake, repo, "sec-a")

    # 122-123, 125-129: sha_of raises GitError initially, fetch recovers origin/main,
    # and also test when sha_of still returns "" after fetch.
    real_sha_of = git.sha_of
    calls = {"n": 0}

    def _flaky_sha_of(cwd: Path, rev: str) -> str:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise git.GitError("missing ref")
        return ""

    monkeypatch.setattr(git, "sha_of", _flaky_sha_of)
    assert (
        queue_post_merge.backfill_security_sensitive_prs(
            repo, root, (pr_a,), base_branch="main"
        )
        == []
    )

    # Now fetch recovers origin/main (line 129), pr has empty head_sha (136->140),
    # first remote_ref FETCH_HEAD returns "" (149->141), second remote_ref succeeds!
    pr_empty_head = replace(pr_a, head_sha="", labels=(DEFAULT_LABEL,))
    seq = iter(["", "", "main_sha_resolved", "", "head_sha_resolved"])

    def _scripted_sha_of(_cwd: Path, _rev: str) -> str:
        return next(seq)

    monkeypatch.setattr(git, "sha_of", _scripted_sha_of)
    monkeypatch.setattr(git, "run", lambda *_a, **_kw: "")
    monkeypatch.setattr(queue_post_merge, "_has_origin_remote", lambda _r: True)
    monkeypatch.setattr(repo.pr, "head_ref", lambda _n: "refs/pull/1/head")
    monkeypatch.setattr(
        queue_post_merge,
        "explain_privileged_diff",
        lambda _root, _base, *, head_ref: ("touches CI workflow",),
    )
    out = queue_post_merge.backfill_security_sensitive_prs(
        repo, root, (pr_empty_head,), base_branch="main"
    )
    assert len(out) == 1

    # 162->169 (already has label), 169->178 (already has marker),
    # and 171->178 + 178->134 (new_body == pr.body and updated_parts empty).
    monkeypatch.setattr(git, "sha_of", lambda _cwd, _rev: "resolved_sha")
    pr_has_label = replace(
        pr_a,
        labels=(DEFAULT_LABEL, SECURITY_SENSITIVE_LABEL),
        body="plain body",
    )
    pr_has_marker = replace(
        pr_a,
        labels=(DEFAULT_LABEL,),
        body=f"{SECURITY_WARNING_MARKER}\nalready warned",
    )
    lines_both = queue_post_merge.backfill_security_sensitive_prs(
        repo, root, (pr_has_label, pr_has_marker), base_branch="main"
    )
    assert len(lines_both) == 2

    monkeypatch.setattr(
        queue_post_merge,
        "apply_security_warning_banner",
        lambda body, _reasons: body,
    )
    assert (
        queue_post_merge.backfill_security_sensitive_prs(
            repo, root, (pr_has_label,), base_branch="main"
        )
        == []
    )
    monkeypatch.setattr(git, "sha_of", real_sha_of)
    monkeypatch.undo()

    # check_uncut_releases: 244->251, 249-250, 252 (all base candidates fail/empty).
    local_root = _init_git_repo(tmp_path / "rel-ws")
    rel_calls = {"n": 0}

    def _no_base_sha(_cwd: Path, _rev: str) -> str:
        rel_calls["n"] += 1
        if rel_calls["n"] == 1:
            raise git.GitError("bad rev")
        return ""

    monkeypatch.setattr(git, "sha_of", _no_base_sha)
    assert (
        queue_post_merge.check_uncut_releases(
            repo, local_root, base_branch="main", fetch=False
        )
        == ()
    )
    monkeypatch.setattr(git, "sha_of", real_sha_of)

    # check_uncut_releases: 268-269 (commit_message raises GitError),
    # 311->310 (AboutRun with non-release event), 339->348 (dispatch returns None).
    manifest_payload = {"members": [{"dir": "packages/pkg", "version": "1.0.0"}]}
    manifest_rel = release_manifest_path(("packages/pkg",))
    manifest_file = local_root / manifest_rel
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_text = json.dumps(manifest_payload, indent=2) + "\n"
    manifest_file.write_text(manifest_text, encoding="utf-8")
    trailer = format_manifest_trailer(manifest_payload)
    git.run(local_root, "add", "-A")
    git.run(
        local_root,
        "commit",
        "-m",
        f"chore(release): cut 1.0.0\n\nChangelog-At: abc1234\n{trailer}",
    )
    good_sha = git.sha_of(local_root, "HEAD")
    real_commit_msg = git.commit_message
    monkeypatch.setattr(
        queue_post_merge,
        "_recent_release_candidate_shas",
        lambda _r, _b: ["bad_sha", good_sha],
    )

    def _selective_msg(cwd: Path, rev: str) -> str:
        if rev == "bad_sha":
            raise git.GitError("corrupt commit")
        return real_commit_msg(cwd, rev)

    monkeypatch.setattr(git, "commit_message", _selective_msg)
    monkeypatch.setattr(
        queue_post_merge,
        "runs_about",
        lambda _root, _repo, _sha: (
            (Caused(run_id="77", event="pull_request"),),
            "",
        ),
    )
    monkeypatch.setattr(
        repo.checks, "dispatch", lambda _wf, *, ref="", inputs=None: None
    )
    rel_out = queue_post_merge.check_uncut_releases(
        repo, local_root, base_branch="main", fetch=False
    )
    assert len(rel_out) == 1
    assert "(run " not in rel_out[0]


def test_post_merge_yaml_legs_traces_and_dispatch_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 404->408 and 406->408 in _parse_yaml_list_value.
    yaml_text = (
        "on:\n"
        "  push:\n"
        "    paths:\n"
        "      nested_note: ignored\n"
        "      -\n"
        "      - 'docs/**'\n"
    )
    assert queue_post_merge.parse_workflow_push_paths(yaml_text) == ("docs/**",)

    # 549->554 (no workshop.toml), 552->554 (workshop.toml without [ci]),
    # 562->561 (empty leg in proved_tree.legs).
    no_contract_dir = tmp_path / "no-contract"
    no_contract_dir.mkdir()
    pt = ProvedTree(
        tree="t1",
        branch="livery-queue/batch-1",
        run="91",
        sha="deadbeef",
        legs=("", "custom-leg"),
        when="2026-12-20T00:00:00Z",
    )
    legs_no_file = queue_post_merge._expected_main_legs_unjudged(no_contract_dir, pt)
    assert "custom-leg" in legs_no_file

    no_ci_dir = tmp_path / "no-ci"
    no_ci_dir.mkdir()
    (no_ci_dir / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n',
        encoding="utf-8",
    )
    legs_no_ci = queue_post_merge._expected_main_legs_unjudged(no_ci_dir, pt)
    assert "custom-leg" in legs_no_ci

    # 590->583 in promote_main_proved_inline (rev-parse returns empty string).
    promo_root = _init_git_repo(tmp_path / "promo-ws")
    monkeypatch.setattr(git, "run", lambda *_a, **_kw: "   ")
    promoted, promo_why = queue_post_merge.promote_main_proved_inline(
        promo_root, base_branch="main", tip_sha="abc"
    )
    assert promoted is None
    assert "could not resolve git tree id" in promo_why
    monkeypatch.undo()

    # 686->690 and 699->676 in record_landing_traces (record_about returns refusal).
    _fake, repo = _setup_repo()
    monkeypatch.setattr(
        queue_post_merge,
        "record_about",
        lambda *_a, **_kw: "refused by store",
    )
    traces = queue_post_merge.record_landing_traces(
        promo_root,
        repo,
        base_branch="main",
        landed_shas=("sha1234567890",),
        proved_tree=pt,
        environ={"GITHUB_RUN_ID": "55"},
    )
    assert traces == ()
    monkeypatch.undo()

    # 712-713 and 716->714 in _committed_workflow_files.
    wf_root = _init_git_repo(tmp_path / "wf-ws")
    real_git_run = git.run

    def _mock_ls_tree(cwd: Path, *args: str, **kwargs: object) -> str:
        if args[:2] == ("ls-tree", "--name-only"):
            if args[-1] == ".gitea/workflows/":
                raise git.GitError("ls-tree error")
            return ".github/workflows/README.md\n.github/workflows/docs.yml\n"
        return real_git_run(cwd, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(git, "run", _mock_ls_tree)
    assert queue_post_merge._committed_workflow_files(wf_root, "HEAD") == (
        ".github/workflows/docs.yml",
    )
    monkeypatch.undo()

    # 752-753 and 758-759 in dispatch_missed_batch_workflows.
    monkeypatch.setattr(
        git, "sha_of", lambda _cwd, _rev: (_ for _ in ()).throw(git.GitError("bad"))
    )
    assert (
        queue_post_merge.dispatch_missed_batch_workflows(
            repo,
            wf_root,
            base_branch="main",
            pre_batch_base="a",
            landed_shas=("b", "c"),
        )
        == ()
    )
    monkeypatch.setattr(git, "sha_of", lambda _cwd, _rev: "ok_sha")
    monkeypatch.setattr(
        git,
        "changed_between",
        lambda *_a, **_kw: (_ for _ in ()).throw(git.GitError("diff fail")),
    )
    assert (
        queue_post_merge.dispatch_missed_batch_workflows(
            repo,
            wf_root,
            base_branch="main",
            pre_batch_base="a",
            landed_shas=("b", "c"),
        )
        == ()
    )

    # 770, 773, 786-787, 789, 794-795, 797->781, 815, 819-820, 822->764.
    monkeypatch.setattr(
        git,
        "changed_between",
        lambda _cwd, a, _b, _pats: (
            ("docs/guide.md", "site/index.html", "extra/x.txt")
            if a == "pre"
            else ("docs/tip.md",)
        ),
    )
    monkeypatch.setattr(
        queue_post_merge,
        "_committed_workflow_files",
        lambda _r, _tip: (
            ".github/workflows/empty.yml",
            ".github/workflows/nopush.yml",
            ".github/workflows/release.yml",
            ".github/workflows/docs.yml",
            ".github/workflows/site_err.yml",
            ".github/workflows/extra_none.yml",
        ),
    )
    wf_blobs = {
        ".github/workflows/empty.yml": "",
        ".github/workflows/nopush.yml": "name: nopush\non:\n  workflow_dispatch:\n",
        ".github/workflows/release.yml": (
            "on:\n  push:\n    paths:\n      - 'docs/**'\n"
        ),
        ".github/workflows/docs.yml": "on:\n  push:\n    paths:\n      - 'docs/**'\n",
        ".github/workflows/site_err.yml": (
            "on:\n  push:\n    paths:\n      - 'site/**'\n"
        ),
        ".github/workflows/extra_none.yml": (
            "on:\n  push:\n    paths:\n      - 'extra/**'\n"
        ),
    }
    monkeypatch.setattr(git, "file_at", lambda _r, _sha, path: wf_blobs.get(path, ""))
    monkeypatch.setattr(
        queue_post_merge,
        "manifest_paths_in_commit",
        lambda _r, sha: (".release-manifests/m.json",) if sha != "m_nomanifest" else (),
    )

    def _member_msg(_r: Path, sha: str) -> str:
        if sha == "m_giterr":
            raise git.GitError("msg err")
        if sha == "m_nochange":
            return "chore: touched manifest without trailer"
        return "chore(release): cut\n\nChangelog-At: abc1234"

    monkeypatch.setattr(git, "commit_message", _member_msg)

    def _dispatch_wf(
        wf_name: str,
        *,
        ref: str = "",
        inputs: dict[str, str] | None = None,
    ) -> int | None:
        del ref
        if wf_name == "release.yml":
            if inputs and inputs.get("ref") == "m_disp_err":
                raise ForgeError("dispatch failed", status=500)
            return None
        if wf_name == "site_err.yml":
            raise ForgeError("site dispatch failed", status=500)
        return None

    monkeypatch.setattr(repo.checks, "dispatch", _dispatch_wf)
    dispatched = queue_post_merge.dispatch_missed_batch_workflows(
        repo,
        wf_root,
        base_branch="main",
        pre_batch_base="pre",
        landed_shas=(
            "m_nomanifest",
            "m_giterr",
            "m_nochange",
            "m_disp_err",
            "m_disp_none",
            "tip_sha",
        ),
    )
    assert dispatched == (("release.yml", None), ("extra_none.yml", None))
    monkeypatch.undo()

    # 862->865 in post_land_housekeeping (empty promo_msg).
    monkeypatch.setattr(
        queue_post_merge,
        "promote_main_proved_inline",
        lambda _r, *, base_branch, tip_sha="": (None, ""),
    )
    assert (
        queue_post_merge.post_land_housekeeping(
            repo, wf_root, base_branch="main", landed_shas=()
        )
        == ()
    )


def test_batch_models_merges_and_pyproject_remaining_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 199: BatchState.to_dict with pushed=False.
    bs = BatchState(
        batch_id="b1",
        branch="livery-queue/batch-b1",
        base_sha="base",
        tip_sha="tip",
        status="running",
        members=(BatchMember(number=1, head_sha="h1", branch="f1", title="feat: f1"),),
        pushed=False,
    )
    as_dict = bs.to_dict()
    assert as_dict["pushed"] is False

    # 410, 422, 460->459, 462->459 on BatchQueueState red_trees.
    empty_state = BatchQueueState()
    assert empty_state.with_red_tree(RedTreeRecord(tree="")) is empty_state
    assert empty_state.red_tree_for("") is None
    parsed_state = BatchQueueState.from_dict(
        {"red_trees": ["not-a-dict", {"tree": ""}]}
    )
    assert parsed_state.red_trees == ()

    # 613-614: GitBatchStateStore.read handling GitError.
    ws = _init_git_repo(tmp_path / "store-ws")
    gstore = GitBatchStateStore(ws)
    monkeypatch.setattr(
        git,
        "remote_snapshot",
        lambda *_a, **_kw: (_ for _ in ()).throw(git.GitError("snapshot error")),
    )
    assert gstore.read() == BatchQueueState()
    monkeypatch.undo()

    # 636->632: _extract_conflict_paths whitespace path.
    assert (
        queue_batch._extract_conflict_paths(
            "CONFLICT (content): Merge conflict in    \n"
        )
        == ()
    )

    # 766: _refresh_clean_receipts_in_tree when cat-file on candidate path fails.
    (ws / ".workshop-rendered").write_text(
        json.dumps({"ghost.txt": "old_digest"}) + "\n",
        encoding="utf-8",
    )
    git.run(ws, "add", ".workshop-rendered")
    git.run(ws, "commit", "-m", "chore: add ghost receipt")
    tree_with_ghost = git.run(ws, "rev-parse", "HEAD:").strip()
    assert (
        queue_batch._refresh_clean_receipts_in_tree(
            ws,
            tree=tree_with_ghost,
            shared_paths=frozenset({"ghost.txt"}),
        )
        == tree_with_ghost
    )

    # 814-815 and 859: 3-way merge where ours == base and theirs changed/deleted.
    assert queue_batch._three_way_merge_str_map(
        {"a": "1", "b": "2"},
        {"a": "1", "b": "2"},
        {"a": "9"},
    ) == {"a": "9"}
    assert queue_batch._three_way_merge_json_map(
        {"a": 1, "b": 2},
        {"a": 1, "b": 2},
        {"a": 9},
    ) == {"a": 9}

    # 903->905: _parse_codeowners blank line after rule lines.
    parsed_co = queue_batch._parse_codeowners("# header\n/a @team\n\n/b @team\n")
    assert parsed_co is not None
    assert list(parsed_co[1]) == ["/a", "/b"]

    # _parse_root_pyproject edge branches:
    # 1022: duplicate [tool.uv.sources] line via multiline string.
    assert (
        queue_batch._parse_root_pyproject(
            'x = """\n[tool.uv.sources]\n"""\n[tool.uv.sources]\n'
        )
        is None
    )
    # 1024->1045: [tool.uv.sources] at EOF.
    parsed_eof_sources = queue_batch._parse_root_pyproject("[tool.uv.sources]\n")
    assert parsed_eof_sources is not None
    assert parsed_eof_sources.sources == {}
    # 1042: line inside [tool.uv.sources] without '=' via multiline value.
    assert (
        queue_batch._parse_root_pyproject(
            '[tool.uv.sources]\na = """\nno_equals_line\n"""\n'
        )
        is None
    )
    # 1050: duplicate members = [ inside [tool.uv.workspace].
    assert (
        queue_batch._parse_root_pyproject(
            '[tool.uv.workspace]\nx = """\nmembers = ["a"]\n"""\nmembers = ["b"]\n'
        )
        is None
    )
    # 1056->1061: multiline members = [ where closing ']' shares line with item.
    parsed_inline_close = queue_batch._parse_root_pyproject(
        '[tool.uv.workspace]\nmembers = [\n  "packages/a" ]\n'
    )
    assert parsed_inline_close is not None
    assert parsed_inline_close.members == ("packages/a",)
    # 1073: duplicate dev = [ inside [dependency-groups].
    assert (
        queue_batch._parse_root_pyproject(
            '[dependency-groups]\nx = """\ndev = []\n"""\ndev = []\n'
        )
        is None
    )
    # 1086->1108 and 1109: dev = [ reaching EOF without standalone ']'.
    assert (
        queue_batch._parse_root_pyproject(
            '[dependency-groups]\nx = """\ndev = [\n"pytest",\n# close """'
        )
        is None
    )

    # 1135 and 1148: _merge_dev_subblock branches.
    assert queue_batch._merge_dev_subblock(("a",), ("a",), ("a", "b")) == ("a", "b")
    assert (
        queue_batch._merge_dev_subblock(("a>=1",), ("a>=1", "a>=2"), ("b>=1",)) is None
    )

    # 1163, 1200, 1254->1245, 1262-1263 in _three_way_merge_root_pyproject.
    assert (
        queue_batch._three_way_merge_root_pyproject("bad = [", "a = 1\n", "a = 1\n")
        is None
    )
    base_py = "[tool.uv.sources]\npkg = { workspace = true }\n"
    ours_py = '[tool.uv.sources]\npkg = { path = "a" }\n'
    theirs_py = '[tool.uv.sources]\npkg = { path = "b" }\n'
    assert (
        queue_batch._three_way_merge_root_pyproject(base_py, ours_py, theirs_py) is None
    )

    empty_region_base = (
        '[project]\nname = "demo"\n'
        "# -- workshop: region tables, yours --\n"
        "# -- workshop: end tables --\n"
    )
    empty_region_ours = (
        '[project]\nname = "demo"\n'
        '[tool.uv.workspace]\nmembers = ["a"]\n'
        "# -- workshop: region tables, yours --\n"
        "# -- workshop: end tables --\n"
    )
    merged_empty_reg = queue_batch._three_way_merge_root_pyproject(
        empty_region_base, empty_region_ours, empty_region_base
    )
    assert merged_empty_reg is not None

    dup_ours = (
        '[project]\nname = "demo"\n[tool.dup]\nk = 1\n'
        "# -- workshop: region tables, yours --\n"
        "# -- workshop: end tables --\n"
    )
    dup_theirs = (
        '[project]\nname = "demo"\n'
        "# -- workshop: region tables, yours --\n"
        "[tool.dup]\nk = 2\n"
        "# -- workshop: end tables --\n"
    )
    assert (
        queue_batch._three_way_merge_root_pyproject(
            empty_region_base, dup_ours, dup_theirs
        )
        is None
    )


def test_batch_heal_and_git_builder_remaining_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _origin, ws = _init_origin_and_clone(tmp_path, "heal-ws")
    head_sha = git.sha_of(ws, "HEAD")
    head_tree = git.run(ws, "rev-parse", "HEAD:").strip()

    # 1339-1340: git.file_at raising GitError on CODEOWNERS.
    monkeypatch.setattr(
        git, "file_at", lambda *_a, **_kw: (_ for _ in ()).throw(git.GitError("io"))
    )
    assert (
        queue_batch._heal_rendered_manifest_tree(
            ws,
            merge_base_sha=head_sha,
            tip_sha=head_sha,
            head_sha=head_sha,
            conflict_tree=head_tree,
            conflict_paths=("CODEOWNERS",),
        )
        is None
    )

    # 1370-1371 (invalid JSON receipt) and 1377 (non-mapping JSON receipt).
    monkeypatch.setattr(git, "file_at", lambda *_a, **_kw: "{bad json")
    assert (
        queue_batch._heal_rendered_manifest_tree(
            ws,
            merge_base_sha=head_sha,
            tip_sha=head_sha,
            head_sha=head_sha,
            conflict_tree=head_tree,
            conflict_paths=(".workshop-rendered",),
        )
        is None
    )
    monkeypatch.setattr(git, "file_at", lambda *_a, **_kw: "[1, 2, 3]")
    assert (
        queue_batch._heal_rendered_manifest_tree(
            ws,
            merge_base_sha=head_sha,
            tip_sha=head_sha,
            head_sha=head_sha,
            conflict_tree=head_tree,
            conflict_paths=(".workshop-rendered",),
        )
        is None
    )
    monkeypatch.undo()

    # 1418-1434: CODEOWNERS healed while .workshop-rendered is NOT in conflict_paths:
    # (a) no .workshop-rendered in conflict_tree,
    # (b) invalid JSON .workshop-rendered in conflict_tree,
    # (c) dict .workshop-rendered without CODEOWNERS key,
    # (d) dict .workshop-rendered with stale CODEOWNERS digest.
    def _commit_files(files: dict[str, str], msg: str) -> tuple[str, str]:
        for rel, content in files.items():
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        git.run(ws, "add", "-A")
        git.run(ws, "commit", "-m", msg)
        return git.sha_of(ws, "HEAD"), git.run(ws, "rev-parse", "HEAD:").strip()

    mb_sha, tree_no_receipt = _commit_files({"CODEOWNERS": "# hdr\n/m @root\n"}, "mb")
    git.run(ws, "checkout", "-b", "ours-co")
    ours_sha, _ = _commit_files({"CODEOWNERS": "# hdr\n/a @alice\n/m @root\n"}, "ours")
    git.run(ws, "checkout", "main")
    git.run(ws, "checkout", "-b", "theirs-co")
    theirs_sha, _ = _commit_files(
        {"CODEOWNERS": "# hdr\n/m @root\n/z @zed\n"}, "theirs"
    )
    git.run(ws, "checkout", "main")

    assert (
        queue_batch._heal_rendered_manifest_tree(
            ws,
            merge_base_sha=mb_sha,
            tip_sha=ours_sha,
            head_sha=theirs_sha,
            conflict_tree=tree_no_receipt,
            conflict_paths=("CODEOWNERS",),
        )
        is not None
    )

    _, tree_bad_json = _commit_files({".workshop-rendered": "{not-json"}, "bad-json")
    assert (
        queue_batch._heal_rendered_manifest_tree(
            ws,
            merge_base_sha=mb_sha,
            tip_sha=ours_sha,
            head_sha=theirs_sha,
            conflict_tree=tree_bad_json,
            conflict_paths=("CODEOWNERS",),
        )
        is not None
    )

    _, tree_list_json = _commit_files({".workshop-rendered": "[1]\n"}, "list-json")
    assert (
        queue_batch._heal_rendered_manifest_tree(
            ws,
            merge_base_sha=mb_sha,
            tip_sha=ours_sha,
            head_sha=theirs_sha,
            conflict_tree=tree_list_json,
            conflict_paths=("CODEOWNERS",),
        )
        is not None
    )

    _, tree_other_key = _commit_files(
        {".workshop-rendered": json.dumps({"other.txt": "123"}) + "\n"},
        "other-key",
    )
    assert (
        queue_batch._heal_rendered_manifest_tree(
            ws,
            merge_base_sha=mb_sha,
            tip_sha=ours_sha,
            head_sha=theirs_sha,
            conflict_tree=tree_other_key,
            conflict_paths=("CODEOWNERS",),
        )
        is not None
    )

    _, tree_stale_co = _commit_files(
        {".workshop-rendered": json.dumps({"CODEOWNERS": "stale_digest"}) + "\n"},
        "stale-co",
    )
    healed_with_refresh = queue_batch._heal_rendered_manifest_tree(
        ws,
        merge_base_sha=mb_sha,
        tip_sha=ours_sha,
        head_sha=theirs_sha,
        conflict_tree=tree_stale_co,
        conflict_paths=("CODEOWNERS",),
    )
    assert healed_with_refresh is not None
    refreshed_json = json.loads(
        git.run(ws, "cat-file", "-p", f"{healed_with_refresh}:.workshop-rendered")
    )
    assert refreshed_json["CODEOWNERS"] != "stale_digest"

    # GitBatchBuilder: 1481, 1489->1493, 1492, 1493->exit, 1521->1523, 1558->1569.
    gb = GitBatchBuilder(ws)
    assert not gb._has_object("")
    gb._ensure_commit("0" * 40, ref="")
    gb._ensure_commit("", ref="refs/heads/nonexistent")

    # Push a branch from a second clone so ws doesn't have the object yet -> 1492!
    other_clone = tmp_path / "other-clone"
    git.run(tmp_path, "clone", str(tmp_path / "heal-ws-origin.git"), "other-clone")
    git.run(other_clone, "config", "user.name", "Test")
    git.run(other_clone, "config", "user.email", "test@example.invalid")
    git.run(other_clone, "config", "commit.gpgsign", "false")
    git.run(other_clone, "checkout", "-b", "remote-only")
    (other_clone / "remote.txt").write_text("from remote\n", encoding="utf-8")
    git.run(other_clone, "add", "remote.txt")
    git.run(other_clone, "commit", "-m", "feat: remote commit")
    remote_sha = git.sha_of(other_clone, "HEAD")
    git.run(other_clone, "push", "origin", "remote-only")

    assert not gb._has_object(remote_sha)
    gb._ensure_commit(remote_sha, ref="refs/heads/remote-only")
    assert gb._has_object(remote_sha)

    # 1521->1523: _merge_step with empty merge_base_sha.
    tree_res, reason_res, _ = gb._merge_step(
        tip=head_sha, head_sha=head_sha, merge_base_sha=""
    )
    assert tree_res is not None
    assert reason_res == ""

    # 1558->1569: _merge_step when merge-tree fails without a 40-hex conflict tree.
    monkeypatch.setattr(
        git,
        "call",
        lambda *_a, **_kw: FootmanResult(128, stdout="fatal: bad object", stderr=""),
    )
    bad_tree, bad_reason, bad_paths = gb._merge_step(
        tip=head_sha, head_sha=remote_sha, merge_base_sha=head_sha
    )
    assert bad_tree is None
    assert "fatal: bad object" in bad_reason
    assert bad_paths == ()
    monkeypatch.undo()

    # 1743->1745: FakeBatchBuilder with on_push returning "".
    fb = FakeBatchBuilder(on_push=lambda _b, _t, _m: "")
    synth = fb.synthesize(
        "base",
        (BatchMember(number=1, head_sha="h1", branch="f1", title="feat: f1"),),
    )
    assert isinstance(synth, SynthesizedBatch)


def test_batched_helpers_and_landing_remaining_branches() -> None:
    fake, repo = _setup_repo()
    pr1 = _open_pr(fake, repo, "b-1")
    pr2 = _open_pr(fake, repo, "b-2")

    # 264->263: _cancel_active_runs when run is already completed.
    queue_batched._cancel_active_runs(repo, pr1.head_sha)

    # 293: _is_batch_stale when PR in queued_by_num is closed.
    closed_pr = replace(pr1, state="closed")
    slot1 = BatchState(
        batch_id="s1",
        branch="livery-queue/batch-s1",
        base_sha=repo.branch_sha("main") or "",
        tip_sha="tip1",
        status="running",
        members=(
            BatchMember(
                number=pr1.number,
                head_sha=pr1.head_sha,
                branch="b-1",
                title="feat: b-1",
            ),
        ),
    )
    assert "no longer open" in queue_batched._is_batch_stale(
        repo,
        slot1,
        queued_by_num={pr1.number: closed_pr},
        expected_base=slot1.base_sha,
        forge_kind="github",
    )

    # 316 and 317->319: _cancel_slots with unpushed slot and cancel_runs=False.
    fb = FakeBatchBuilder()
    unpushed_slot = replace(slot1, pushed=False)
    queue_batched._cancel_slots(
        repo, (unpushed_slot, slot1), builder=fb, cancel_runs=False
    )
    assert fb.deleted_branches == [slot1.branch]

    # 363: _record_red_tree when active has no expected_trees.
    mstore = MemoryBatchStateStore()
    queue_batched._record_red_tree(mstore, slot1, detail="boom")
    assert mstore.read().red_trees == ()

    # 422: _has_ready_urgent_pr when urgent head PR is closed.
    closed_urgent = replace(pr1, state="closed", labels=(DEFAULT_URGENT_LABEL,))
    assert not queue_batched._has_ready_urgent_pr(
        repo,
        (closed_urgent,),
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="github",
    )

    # 459->exit: _retire_slots when state_store already has empty slots.
    queue_batched._retire_slots(
        repo,
        unpushed_slot,
        (),
        builder=fb,
        state_store=MemoryBatchStateStore(),
        cancel_runs=False,
        reason="noop",
    )

    # 558 and 567 in _merge_member_with_settle.
    member1 = BatchMember(
        number=pr1.number, head_sha=pr1.head_sha, branch="b-1", title="feat: b-1"
    )
    fake_m, repo_m = _setup_repo()
    pr_m = _open_pr(fake_m, repo_m, "m-1")
    repo_m.pr.merge_now(pr_m.number, title="feat: m-1")
    # Now pr_m is already merged; merge_now raises ForgeError -> refreshed.merged.
    queue_batched._merge_member_with_settle(
        repo_m,
        BatchMember(
            number=pr_m.number,
            head_sha=pr_m.head_sha,
            branch="m-1",
            title="feat: m-1",
        ),
        base_branch="main",
        expected_main="any",
        title="t",
        message="m",
        forge_kind="github",
        sleep=lambda _s: None,
    )

    # 567: merge_now raises ForgeError while base_branch moved != expected_main.
    fake_mv, repo_mv = _setup_repo()
    pr_mv = _open_pr(fake_mv, repo_mv, "mv-1")
    orig_merge_now = repo_mv.pr.merge_now

    def _fail_merge(*_a: object, **_kw: object) -> None:
        raise ForgeError("try again", status=405)

    _patch(repo_mv.pr, "merge_now", _fail_merge)
    with pytest.raises(ForgeError):
        queue_batched._merge_member_with_settle(
            repo_mv,
            BatchMember(
                number=pr_mv.number,
                head_sha=pr_mv.head_sha,
                branch="mv-1",
                title="feat: mv-1",
            ),
            base_branch="main",
            expected_main="stale_expected_main",
            title="t",
            message="m",
            forge_kind="github",
            sleep=lambda _s: None,
        )
    _patch(repo_mv.pr, "merge_now", orig_merge_now)

    # _land_batch: 632->636, 634->636, 640->642, 732->734, 756->767.
    # 756->767: empty members batch -> landed_count == 0.
    empty_batch = replace(slot1, status="landing", members=(), pushed=False)
    acts_empty, aborted_empty = queue_batched._land_batch(
        repo,
        empty_batch,
        base_branch="main",
        builder=fb,
        state_store=MemoryBatchStateStore(),
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
    )
    assert acts_empty == []
    assert not aborted_empty

    # 640->642: landed_count == 0 and current_main != expected_main.
    moved_batch = replace(
        slot1,
        status="landing",
        base_sha="old_base_sha",
        members=(member1,),
        pushed=False,
    )
    acts_moved, aborted_moved = queue_batched._land_batch(
        repo,
        moved_batch,
        base_branch="main",
        builder=fb,
        state_store=MemoryBatchStateStore(),
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
    )
    assert aborted_moved
    assert "moved mid-landing" in acts_moved[0].detail

    # 632->636 and 634->636: two already-merged PRs when branch_sha is "" or same.
    fake_lm, repo_lm = _setup_repo()
    pr_lm1 = _open_pr(fake_lm, repo_lm, "lm-1")
    pr_lm2 = _open_pr(fake_lm, repo_lm, "lm-2")
    repo_lm.pr.merge_now(pr_lm1.number, title="feat: lm-1")
    repo_lm.pr.merge_now(pr_lm2.number, title="feat: lm-2")
    two_merged_batch = BatchState(
        batch_id="lm",
        branch="livery-queue/batch-lm",
        base_sha="b0",
        tip_sha="t0",
        status="landing",
        members=(
            BatchMember(
                number=pr_lm1.number,
                head_sha=pr_lm1.head_sha,
                branch="lm-1",
                title="feat: lm-1",
            ),
            BatchMember(
                number=pr_lm2.number,
                head_sha=pr_lm2.head_sha,
                branch="lm-2",
                title="feat: lm-2",
            ),
        ),
        pushed=False,
    )
    orig_bsha = repo_lm.branch_sha
    _patch(repo_lm, "branch_sha", lambda _b: "")
    queue_batched._land_batch(
        repo_lm,
        two_merged_batch,
        base_branch="main",
        builder=fb,
        state_store=MemoryBatchStateStore(),
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
    )
    _patch(repo_lm, "branch_sha", lambda _b: "same_main_sha")
    queue_batched._land_batch(
        repo_lm,
        two_merged_batch,
        base_branch="main",
        builder=fb,
        state_store=MemoryBatchStateStore(),
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
    )
    _patch(repo_lm, "branch_sha", orig_bsha)

    # 732->734: fresh merge succeeds and branch_sha returns "" afterwards.
    fake_nb, repo_nb = _setup_repo()
    pr_nb = _open_pr(fake_nb, repo_nb, "nb-1")
    _patch(repo_nb, "branch_sha", lambda _b: "")
    nb_batch = BatchState(
        batch_id="nb",
        branch="livery-queue/batch-nb",
        base_sha="",
        tip_sha="t0",
        status="landing",
        members=(
            BatchMember(
                number=pr_nb.number,
                head_sha=pr_nb.head_sha,
                branch="nb-1",
                title="feat: nb-1",
            ),
        ),
        pushed=False,
    )
    acts_nb, aborted_nb = queue_batched._land_batch(
        repo_nb,
        nb_batch,
        base_branch="main",
        builder=fb,
        state_store=MemoryBatchStateStore(),
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
    )
    assert not aborted_nb
    assert acts_nb[0].action == "merged"

    # 836->846, 864, 866, 875->891 in _launch_batch_outcome.
    class _GhostConflictBuilder(FakeBatchBuilder):
        def synthesize(
            self,
            base_sha: str,
            members: Sequence[BatchMember],
            *,
            base_branch: str = "main",
            head_ref: object = None,
            main_sha: str = "",
            main_branch: str = "main",
            upstream_members: Sequence[int] = (),
        ) -> ConflictResult:
            del (
                base_sha,
                members,
                base_branch,
                head_ref,
                main_sha,
                main_branch,
                upstream_members,
            )
            return ConflictResult(
                kind="base-conflict", pr_number=9999, reason="unknown member"
            )

    ghost_actions: list[queue_engine.QueueEntry] = []
    launched_ghost, _ = queue_batched._launch_batch_outcome(
        repo,
        base_sha="base0",
        base_branch="main",
        candidates=(pr1,),
        priority="normal",
        parent_batch="",
        builder=_GhostConflictBuilder(),
        state_store=MemoryBatchStateStore(),
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        actions=ghost_actions,
    )
    assert launched_ghost is None
    assert ghost_actions == []

    # 864, 866 (2-PR red_rec bisect carrying cur_parent + red_rec.parent_batch)
    # and 875->891 (1-PR red_rec when existing_slots is non-empty).
    det_builder = FakeBatchBuilder(
        tree_for=lambda _base, mems: f"tree-{'-'.join(str(m.number) for m in mems)}"
    )
    red_store = MemoryBatchStateStore(
        BatchQueueState(
            red_trees=(
                RedTreeRecord(
                    tree=f"tree-{pr1.number}-{pr2.number}",
                    batch_branch="livery-queue/batch-red2",
                    parent_batch="livery-queue/batch-gp",
                    detail="2-pr red",
                ),
                RedTreeRecord(
                    tree=f"tree-{pr1.number}",
                    batch_branch="livery-queue/batch-red1",
                    detail="1-pr red",
                ),
            )
        )
    )
    red_actions: list[queue_engine.QueueEntry] = []
    launched_red_ds, _ = queue_batched._launch_batch_outcome(
        repo,
        base_sha="base0",
        base_branch="main",
        candidates=(pr1, pr2),
        priority="normal",
        parent_batch="livery-queue/batch-cur",
        builder=det_builder,
        state_store=red_store,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        actions=red_actions,
        existing_slots=(slot1,),
    )
    assert launched_red_ds is None
    assert red_actions == []


def test_batched_collect_speculative_and_tick_remaining_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # _collect_ready_prefix: 1073, 1094->1096, 1109, 1127, 1135->1137, 1161, 1191.
    fake, repo = _setup_repo()
    assert queue_batched._collect_ready_prefix(
        repo,
        (),
        max_batch_size=4,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="github",
        root=None,
        flaky_lookup=None,
        actions=[],
    ) == ([], False)

    pr_conflict = _open_pr(fake, repo, "c-conf")
    pr_red = _open_pr(fake, repo, "c-red", outcome="failure")
    pr_ready = _open_pr(fake, repo, "c-ready")
    pr_comp = _open_pr(fake, repo, "c-comp")

    holds = {pr_conflict.number: "dirty", pr_comp.number: "unknown"}
    monkeypatch.setattr(repo.pr, "merge_hold", lambda num: holds.get(num, "clean"))
    acts_nostore: list[queue_engine.QueueEntry] = []
    ready_out, halted_out = queue_batched._collect_ready_prefix(
        repo,
        (pr_conflict, pr_red, pr_ready, pr_comp),
        max_batch_size=4,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="github",
        root=None,
        flaky_lookup=None,
        actions=acts_nostore,
        state_store=None,
    )
    assert [p.number for p in ready_out] == [pr_ready.number]
    assert not halted_out
    assert [a.action for a in acts_nostore] == ["evicted-conflict", "evicted-red"]
    monkeypatch.undo()

    # 1127: 2nd PR is red + flaky -> breaks preserving ready[0].
    fake2, repo2 = _setup_repo()
    pr2_ok = _open_pr(fake2, repo2, "ok-1")
    pr2_flaky = _open_pr(fake2, repo2, "flaky-2", outcome="failure")
    ready_flaky, _ = queue_batched._collect_ready_prefix(
        repo2,
        (pr2_ok, pr2_flaky),
        max_batch_size=4,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="github",
        root=None,
        flaky_lookup=lambda _sha, _br: ("pkg/a",),
        actions=[],
    )
    assert [p.number for p in ready_flaky] == [pr2_ok.number]

    # 1161: 2nd PR has unfinished check -> breaks preserving ready[0].
    fake3, repo3 = _setup_repo()
    pr3_ok = _open_pr(fake3, repo3, "ok-3")
    pr3_unfin = _open_pr(fake3, repo3, "unfin-3", settle=False)
    unfin_runs = repo3.checks.runs(head_sha=pr3_unfin.head_sha)
    repo3.checks.cancel_run(unfin_runs[0].id)
    ready_unfin, _ = queue_batched._collect_ready_prefix(
        repo3,
        (pr3_ok, pr3_unfin),
        max_batch_size=4,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="github",
        root=None,
        flaky_lookup=None,
        actions=[],
    )
    assert [p.number for p in ready_unfin] == [pr3_ok.number]

    # 1191: 2nd PR has review hold while 1st PR is approved -> keeps ready[0].
    fake4, repo4 = _setup_repo()
    pr4_ok = _open_pr(fake4, repo4, "ok-4")
    pr4_held = _open_pr(fake4, repo4, "held-4")
    fake4.set_protection("acme", "demo", "main", Protection(required_approvals=1))
    fake4.review("acme", "demo", pr4_ok.number, "reviewer", "approved")
    ready_held, _ = queue_batched._collect_ready_prefix(
        repo4,
        (pr4_ok, pr4_held),
        max_batch_size=4,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        forge_kind="github",
        root=None,
        flaky_lookup=None,
        actions=[],
    )
    assert [p.number for p in ready_held] == [pr4_ok.number]

    # _fill_speculative_slots: 1252, 1255, 1265.
    fake_sp, repo_sp = _setup_repo()
    pr_urg = _open_pr(fake_sp, repo_sp, "urg-1", label=DEFAULT_URGENT_LABEL)
    pr_norm = _open_pr(fake_sp, repo_sp, "norm-1")
    fb = FakeBatchBuilder()
    ms = MemoryBatchStateStore()
    queue_batched._fill_speculative_slots(
        repo_sp,
        [],
        queued=(pr_norm,),
        max_slots=2,
        max_batch_size=2,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        forge_kind="github",
        root=None,
        builder=fb,
        state_store=ms,
        flaky_lookup=None,
        actions=[],
    )
    lead_bisect = BatchState(
        batch_id="lb",
        branch="livery-queue/batch-lb",
        base_sha="b0",
        tip_sha="t0",
        status="running",
        members=(
            BatchMember(
                number=pr_norm.number,
                head_sha=pr_norm.head_sha,
                branch="norm-1",
                title="feat: norm-1",
            ),
        ),
        parent_batch="livery-queue/batch-old",
    )
    slots_bisect = [lead_bisect]
    queue_batched._fill_speculative_slots(
        repo_sp,
        slots_bisect,
        queued=(pr_norm,),
        max_slots=2,
        max_batch_size=2,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        forge_kind="github",
        root=None,
        builder=fb,
        state_store=ms,
        flaky_lookup=None,
        actions=[],
    )
    assert len(slots_bisect) == 1

    lead_normal = replace(lead_bisect, parent_batch="")
    slots_normal = [lead_normal]
    queue_batched._fill_speculative_slots(
        repo_sp,
        slots_normal,
        queued=(pr_urg, pr_norm),
        max_slots=2,
        max_batch_size=2,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        forge_kind="github",
        root=None,
        builder=fb,
        state_store=ms,
        flaky_lookup=None,
        actions=[],
    )
    assert len(slots_normal) == 1

    # batched_queue_tick: 1396 (security backfill) and 1445-1446 (parent_batch).
    fake_t1, repo_t1 = _setup_repo()
    pr_t1 = _open_pr(fake_t1, repo_t1, "t1")
    monkeypatch.setattr(
        queue_batched,
        "backfill_security_sensitive_prs",
        lambda _repo, _root, _prs, *, base_branch: ["  security: backfilled notice"],
    )
    landing_slot = BatchState(
        batch_id="land1",
        branch="livery-queue/batch-land1",
        base_sha=repo_t1.branch_sha("main") or "",
        tip_sha="tip-land1",
        status="landing",
        members=(
            BatchMember(
                number=pr_t1.number,
                head_sha=pr_t1.head_sha,
                branch="t1",
                title="feat: t1",
            ),
        ),
        parent_batch="livery-queue/batch-parent1",
        pushed=False,
    )
    res_t1 = queue_batched.batched_queue_tick(
        repo_t1,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(landing_slot,))),
    )
    assert res_t1.actions[0].action == "merged"
    assert "security: backfilled notice" in capsys.readouterr().out
    monkeypatch.setattr(
        queue_batched,
        "backfill_security_sensitive_prs",
        queue_post_merge.backfill_security_sensitive_prs,
    )

    # 1520 (active proved-tree aborts) and 1536-1537 (active proved-tree parent_batch).
    fake_t2, repo_t2 = _setup_repo()
    pr_t2 = _open_pr(fake_t2, repo_t2, "t2")
    running_proved = BatchState(
        batch_id="rp2",
        branch="livery-queue/batch-rp2",
        base_sha=repo_t2.branch_sha("main") or "",
        tip_sha="tip-rp2",
        status="running",
        members=(
            BatchMember(
                number=pr_t2.number,
                head_sha=pr_t2.head_sha,
                branch="t2",
                title="feat: t2",
                expected_tree="proved-tree-2",
            ),
        ),
        parent_batch="livery-queue/batch-parent2",
        pushed=False,
    )
    orig_m2 = repo_t2.pr.merge_now
    _patch(
        repo_t2.pr,
        "merge_now",
        lambda *_a, **_kw: (_ for _ in ()).throw(ForgeError("abort", status=500)),
    )
    res_abort_proved = queue_batched.batched_queue_tick(
        repo_t2,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(running_proved,))),
        tree_proved=lambda t: t == "proved-tree-2",
    )
    assert "landing paused" in res_abort_proved.actions[0].detail
    _patch(repo_t2.pr, "merge_now", orig_m2)

    res_ok_proved = queue_batched.batched_queue_tick(
        repo_t2,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(running_proved,))),
        tree_proved=lambda t: t == "proved-tree-2",
    )
    assert res_ok_proved.actions[0].action == "merged"

    # 1680: early-fail 1-PR bisect slot with parent_batch.
    fake_ef, repo_ef = _setup_repo()
    pr_ef = _open_pr(fake_ef, repo_ef, "ef-1")
    ef_slot = BatchState(
        batch_id="ef1",
        branch="livery-queue/batch-ef1",
        base_sha=repo_ef.branch_sha("main") or "",
        tip_sha="tip-ef1",
        status="running",
        members=(
            BatchMember(
                number=pr_ef.number,
                head_sha=pr_ef.head_sha,
                branch="ef-1",
                title="feat: ef-1",
                expected_tree="tree-ef1",
            ),
        ),
        parent_batch="livery-queue/batch-ef-parent",
    )
    ef_run = Run(
        id=901,
        workflow="ci.yml",
        status="running",
        conclusion="",
        head_sha="tip-ef1",
        event="push",
    )
    monkeypatch.setattr(
        repo_ef.checks,
        "runs",
        lambda *, head_sha="", workflow="", limit=20: (
            (ef_run,) if head_sha == "tip-ef1" else ()
        ),
    )
    monkeypatch.setattr(
        repo_ef.checks,
        "jobs",
        lambda run_id: (
            (
                Job(id=1, name="linux", status="completed", conclusion="failure"),
                Job(
                    id=2,
                    name=DEFAULT_REQUIRED_CONTEXT,
                    status="running",
                    conclusion="",
                ),
            )
            if run_id == 901
            else ()
        ),
    )
    res_ef = queue_batched.batched_queue_tick(
        repo_ef,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(ef_slot,))),
    )
    assert res_ef.actions[0].action == "evicted-red"
    monkeypatch.undo()

    # 1761-1762 (unfinished batch check rerun raises ForgeError)
    # and 1802-1803 (red flaky batch check rerun raises ForgeError).
    fake_rr, repo_rr = _setup_repo()
    pr_rr = _open_pr(fake_rr, repo_rr, "rr-1")
    unfin_tip = fake_rr.push("acme", "demo", "livery-queue/batch-unfin", outcome="hang")
    unfin_batch_run = repo_rr.checks.runs(head_sha=unfin_tip)[0]
    repo_rr.checks.cancel_run(unfin_batch_run.id)
    unfin_slot = BatchState(
        batch_id="unfin",
        branch="livery-queue/batch-unfin",
        base_sha=repo_rr.branch_sha("main") or "",
        tip_sha=unfin_tip,
        status="running",
        members=(
            BatchMember(
                number=pr_rr.number,
                head_sha=pr_rr.head_sha,
                branch="rr-1",
                title="feat: rr-1",
            ),
        ),
    )
    monkeypatch.setattr(
        repo_rr.checks,
        "rerun",
        lambda _id: (_ for _ in ()).throw(ForgeError("rerun denied", status=500)),
    )
    res_unfin_err = queue_batched.batched_queue_tick(
        repo_rr,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(unfin_slot,))),
    )
    assert "unfinished batch check" in res_unfin_err.actions[0].detail

    red_tip = fake_rr.push("acme", "demo", "livery-queue/batch-redf", outcome="failure")
    fake_rr.settle("acme", "demo", red_tip)
    red_slot = replace(unfin_slot, batch_id="redf", tip_sha=red_tip)
    res_flaky_err = queue_batched.batched_queue_tick(
        repo_rr,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(red_slot,))),
        flaky_lookup=lambda _sha, _br: ("pkg/flaky",),
    )
    assert res_flaky_err.actions[0].action == "evicted-red"
    monkeypatch.undo()

    # 1942: fork PR at head with pending CI returns immediately.
    fake_fk, repo_fk = _setup_repo()
    _open_pr(fake_fk, repo_fk, "fork-pending", settle=False, is_fork=True)
    res_fk = queue_batched.batched_queue_tick(
        repo_fk,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res_fk.actions[0].action == "waiting"

    # 2006 (single-PR fast-path merge refusal returning non-terminal action)
    # and 2011-2012 (single-PR fast-path merge with git root).
    fake_fp, repo_fp = _setup_repo()
    _open_pr(fake_fp, repo_fp, "fp-1")
    orig_fp_merge = repo_fp.pr.merge_now
    _patch(
        repo_fp.pr,
        "merge_now",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            ForgeError("Please try again later", status=405)
        ),
    )
    res_fp_wait = queue_batched.batched_queue_tick(
        repo_fp,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        forge_kind="gitea",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res_fp_wait.actions[0].action == "waiting"
    _patch(repo_fp.pr, "merge_now", orig_fp_merge)

    git_root = _init_git_repo(tmp_path / "fp-git-ws")
    res_fp_git = queue_batched.batched_queue_tick(
        repo_fp,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        root=git_root,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
    )
    assert res_fp_git.actions[0].action == "merged"

    # 2075: fresh multi-PR batch launch lands immediately via proved-tree and aborts.
    fake_ab, repo_ab = _setup_repo()
    _open_pr(fake_ab, repo_ab, "ab-1")
    _open_pr(fake_ab, repo_ab, "ab-2")
    _patch(
        repo_ab.pr,
        "merge_now",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            ForgeError("abort mid proved launch", status=500)
        ),
    )
    res_ab = queue_batched.batched_queue_tick(
        repo_ab,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        batch_window_seconds=0,
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(),
        tree_proved=lambda _t: True,
    )
    assert "landing paused" in res_ab.actions[0].detail


def test_ensure_main_promoted_inline_and_entry_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cover every branch of ensure_main_promoted_inline and run_queue_tick print."""
    # No git checkout -> empty tuple.
    assert queue_post_merge.ensure_main_promoted_inline(None, base_branch="main") == ()
    empty_dir = tmp_path / "no-git"
    empty_dir.mkdir()
    assert (
        queue_post_merge.ensure_main_promoted_inline(empty_dir, base_branch="main")
        == ()
    )

    # Origin remote fetch + rev-parse failures -> empty tuple.
    remote_bare = tmp_path / "origin.git"
    git.run(tmp_path, "init", "--bare", str(remote_bare))
    ws = _init_git_repo(tmp_path / "ws")
    git.run(ws, "remote", "add", "origin", str(remote_bare))
    git.run(ws, "push", "-u", "origin", "main")

    real_git_run = git.run

    def _fail_rev_parse(cwd: Path, *args: str) -> str:
        if args and args[0] == "rev-parse":
            raise git.GitError("no tree")
        return real_git_run(cwd, *args)

    monkeypatch.setattr(git, "run", _fail_rev_parse)
    assert queue_post_merge.ensure_main_promoted_inline(ws, base_branch="main") == ()
    monkeypatch.setattr(git, "run", real_git_run)

    # Also exercise empty string returned from first candidate before falling back.
    calls = 0

    def _first_empty_rev_parse(cwd: Path, *args: str) -> str:
        nonlocal calls
        if args and args[0] == "rev-parse":
            calls += 1
            if calls == 1:
                return "   "
        return real_git_run(cwd, *args)

    monkeypatch.setattr(git, "run", _first_empty_rev_parse)
    monkeypatch.setattr(queue_post_merge, "state_store", lambda _r: ws)

    @contextlib.contextmanager
    def _noop_snap(*_a: object, **_kw: object) -> Any:
        yield

    monkeypatch.setattr(git, "remote_snapshot", _noop_snap)

    # read_proved_tree -> why / None / branch == "main" / empty legs.
    monkeypatch.setattr(
        queue_post_merge,
        "read_proved_tree",
        lambda *_a, **_kw: (None, "corrupt"),
    )
    assert queue_post_merge.ensure_main_promoted_inline(ws, base_branch="main") == ()
    monkeypatch.setattr(git, "run", real_git_run)

    monkeypatch.setattr(
        queue_post_merge,
        "read_proved_tree",
        lambda *_a, **_kw: (None, ""),
    )
    assert queue_post_merge.ensure_main_promoted_inline(ws, base_branch="main") == ()

    main_pt = ProvedTree(
        tree="abcd1234567890",
        branch="main",
        run="1",
        sha="1111",
        legs=("test-ubuntu-latest-3.14",),
    )
    monkeypatch.setattr(
        queue_post_merge,
        "read_proved_tree",
        lambda *_a, **_kw: (main_pt, ""),
    )
    assert queue_post_merge.ensure_main_promoted_inline(ws, base_branch="main") == ()

    feat_pt = ProvedTree(
        tree="abcd1234567890",
        branch="feat/demo",
        run="2",
        sha="2222",
        legs=("", "test-ubuntu-latest-3.14"),
    )
    monkeypatch.setattr(
        queue_post_merge,
        "read_proved_tree",
        lambda *_a, **_kw: (feat_pt, ""),
    )

    # PROVED_FAMILY.listed -> None.
    monkeypatch.setattr(
        queue_post_merge, "PROVED_FAMILY", SimpleNamespace(listed=lambda _s: None)
    )
    assert queue_post_merge.ensure_main_promoted_inline(ws, base_branch="main") == ()

    # PROVED_FAMILY.listed already contains needed legs -> fast skip.
    monkeypatch.setattr(
        queue_post_merge,
        "PROVED_FAMILY",
        SimpleNamespace(
            listed=lambda _s: [("main", "test-ubuntu-latest-3-14"), ("other", "x")]
        ),
    )
    assert queue_post_merge.ensure_main_promoted_inline(ws, base_branch="main") == ()

    # Missing leg -> promote_proved_tree_to_main returns (False, reason).
    monkeypatch.setattr(
        queue_post_merge,
        "PROVED_FAMILY",
        SimpleNamespace(listed=lambda _s: [("other", "test-ubuntu-latest-3-14")]),
    )
    monkeypatch.setattr(
        queue_post_merge,
        "promote_proved_tree_to_main",
        lambda *_a, **_kw: (False, "refused"),
    )
    skipped = queue_post_merge.ensure_main_promoted_inline(ws, base_branch="main")
    assert skipped == ("  proved: baseline self-heal skipped (refused)",)

    # Missing leg -> promote_proved_tree_to_main succeeds.
    monkeypatch.setattr(
        queue_post_merge,
        "promote_proved_tree_to_main",
        lambda *_a, **_kw: (True, ""),
    )
    healed = queue_post_merge.ensure_main_promoted_inline(ws, base_branch="main")
    assert len(healed) == 1 and "self-healed main baseline from feat/demo" in healed[0]

    # Exception inside state_store -> fail-open skip line.
    def _boom_store(_r: Path) -> Path:
        raise Failed("store offline")

    monkeypatch.setattr(queue_post_merge, "state_store", _boom_store)
    err_out = queue_post_merge.ensure_main_promoted_inline(ws, base_branch="main")
    assert err_out == ("  proved: baseline self-heal skipped (store offline)",)

    # Exercise run_queue_tick printing lines from ensure_main_promoted_inline.
    fake, repo = _setup_repo()
    monkeypatch.setattr(
        queue_entry,
        "_isolated_context",
        lambda _r, **_kw: (fake, repo, QueueConfig()),
    )
    monkeypatch.setattr(
        queue_entry,
        "ensure_main_promoted_inline",
        lambda _r, **_kw: ("  proved: self-healed main baseline",),
    )
    monkeypatch.setattr(queue_entry, "check_uncut_releases", lambda *_a, **_kw: ())
    queue_entry.run_queue_tick(ws, base_branch="main")
    assert "self-healed main baseline" in capsys.readouterr().out

    # Multiline string containing [tool.uv.sources] safely bails (_batch.py 1021->1022).
    dup_sources = (
        '[project]\nname = "demo"\ndescription = """\n[tool.uv.sources]\n"""\n\n'
        "[tool.uv.sources]\nb = { workspace = true }\n"
    )
    assert (
        queue_batch._three_way_merge_root_pyproject(
            dup_sources, dup_sources, dup_sources
        )
        is None
    )

    # _merge_member_with_settle: 0 attempts (546->exit) and merged race (557->558).
    fake_ms, repo_ms = _setup_repo()
    pr_ms = _open_pr(fake_ms, repo_ms, "ms-1")
    member_ms = BatchMember(
        number=pr_ms.number,
        head_sha=pr_ms.head_sha,
        branch="ms-1",
        title="feat: ms-1",
    )
    monkeypatch.setattr(queue_batched, "_LAND_MERGE_ATTEMPTS", 0)
    queue_batched._merge_member_with_settle(
        repo_ms,
        member_ms,
        base_branch="main",
        expected_main="any",
        title="t",
        message="m",
        forge_kind="github",
        sleep=lambda _s: None,
    )
    monkeypatch.setattr(queue_batched, "_LAND_MERGE_ATTEMPTS", 3)
    repo_ms.pr.merge_now(pr_ms.number, title="feat: ms-1")
    _patch(
        repo_ms.pr,
        "merge_now",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            ForgeError("Pull request already merged", status=405)
        ),
    )
    queue_batched._merge_member_with_settle(
        repo_ms,
        member_ms,
        base_branch="main",
        expected_main="any",
        title="t",
        message="m",
        forge_kind="github",
        sleep=lambda _s: None,
    )

    # _launch_batch_outcome when red-tree 1-member number is missing from pr_by_num.
    fake_lb, repo_lb = _setup_repo()
    pr_lb = _open_pr(fake_lb, repo_lb, "lb-1")

    class _GhostRedBuilder(FakeBatchBuilder):
        def synthesize(
            self,
            base_sha: str,
            members: Sequence[BatchMember],
            *,
            base_branch: str = "main",
            head_ref: object = None,
            main_sha: str = "",
            main_branch: str = "main",
            upstream_members: Sequence[int] = (),
        ) -> SynthesizedBatch:
            del (
                members,
                base_branch,
                head_ref,
                main_sha,
                main_branch,
                upstream_members,
            )
            return SynthesizedBatch(
                "ghost",
                "livery-queue/batch-ghost",
                base_sha,
                "tip-ghost",
                (
                    BatchMember(
                        number=9999,
                        head_sha="h9",
                        branch="ghost",
                        title="feat: ghost",
                        expected_tree="red-ghost-tree",
                    ),
                ),
            )

    red_store = MemoryBatchStateStore(
        BatchQueueState(red_trees=(RedTreeRecord(tree="red-ghost-tree", detail="red"),))
    )
    launched_ghost, aborted_ghost = queue_batched._launch_batch_outcome(
        repo_lb,
        base_sha="base0",
        base_branch="main",
        candidates=(pr_lb,),
        priority="normal",
        parent_batch="",
        builder=_GhostRedBuilder(),
        state_store=red_store,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        actions=[],
    )
    assert launched_ghost is None and not aborted_ghost

    # batched_queue_tick red 1-member and 2-member slots missing from queued_by_num.
    monkeypatch.setattr(queue_batched, "_is_batch_stale", lambda *_a, **_kw: "")
    fake_q, repo_q = _setup_repo()
    red_tip_1 = fake_q.push(
        "acme", "demo", "livery-queue/batch-ghost1", outcome="failure"
    )
    fake_q.settle("acme", "demo", red_tip_1)
    ghost_slot_1 = BatchState(
        batch_id="ghost1",
        branch="livery-queue/batch-ghost1",
        base_sha=repo_q.branch_sha("main") or "",
        tip_sha=red_tip_1,
        status="running",
        members=(
            BatchMember(number=8881, head_sha="h1", branch="g1", title="feat: g1"),
        ),
    )
    res_g1 = queue_batched.batched_queue_tick(
        repo_q,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(ghost_slot_1,))),
    )
    assert res_g1.actions == ()

    red_tip_2 = fake_q.push(
        "acme", "demo", "livery-queue/batch-ghost2", outcome="failure"
    )
    fake_q.settle("acme", "demo", red_tip_2)
    ghost_slot_2 = BatchState(
        batch_id="ghost2",
        branch="livery-queue/batch-ghost2",
        base_sha=repo_q.branch_sha("main") or "",
        tip_sha=red_tip_2,
        status="running",
        members=(
            BatchMember(number=8882, head_sha="h2", branch="g2", title="feat: g2"),
            BatchMember(number=8883, head_sha="h3", branch="g3", title="feat: g3"),
        ),
    )
    res_g2 = queue_batched.batched_queue_tick(
        repo_q,
        label=DEFAULT_LABEL,
        urgent_label=DEFAULT_URGENT_LABEL,
        required_context=DEFAULT_REQUIRED_CONTEXT,
        base_branch="main",
        builder=FakeBatchBuilder(),
        state_store=MemoryBatchStateStore(BatchQueueState(slots=(ghost_slot_2,))),
    )
    assert res_g2.actions == ()
