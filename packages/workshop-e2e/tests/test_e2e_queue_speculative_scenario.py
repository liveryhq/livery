"""The whole ``--scenario=queue-speculative`` rehearsal, end to end.

Drives real git repositories against a FakeForge, in the Gitea lane and the
GitLab lane.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from livery import git
from livery.extensions.queue import (
    DEFAULT_LABEL,
    DEFAULT_URGENT_LABEL,
    queue_tick,
)
from livery.forge import Label, RepoConfig
from livery.forge.testing import FakeForge
from livery.workshop import (
    QUEUE_BRANCH_PREFIX,
    read_batch_provenance,
    state_store,
)
from livery.workshop._proved import stamp_batch_proved_trees
from livery.workshop_e2e import _e2e, _e2e_rows
from workshop_e2e_speculative import (
    git_at,
    speculative_workspace,
    squash_branch_to_origin_main,
)


@pytest.mark.parametrize("kind", ["gitea", "gitlab"])
def test_prove_queue_speculative_scenario_end_to_end(
    kind: Literal["gitea", "gitlab"],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full ``--scenario=queue-speculative`` rehearsal across Gitea & GitLab."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    origin, work = speculative_workspace(tmp_path, kind=kind)
    fake = FakeForge()
    repo = fake.create_repo(_e2e.E2E_OWNER, _e2e.E2E_REPO, private=False)
    repo.configure(
        RepoConfig(
            labels=(
                Label(name=DEFAULT_LABEL, color="0e8a16", description="queued"),
                Label(name=DEFAULT_URGENT_LABEL, color="d93f0b", description="urgent"),
            )
        )
    )
    state = fake._repos[(_e2e.E2E_OWNER, _e2e.E2E_REPO)]
    base_sha = git.head_sha(work)
    fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, "main", outcome="success", sha=base_sha)
    fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, base_sha)

    seen_batch_shas: set[str] = set()
    cancelled_runs: list[int] = []
    main_tip_shas: list[str] = []
    phase_b_train2_hung = False

    orig_cancel = repo.checks.cancel_run

    def tracked_cancel(run_id: int, *, force: bool = False) -> None:
        cancelled_runs.append(run_id)
        orig_cancel(run_id, force=force)

    monkeypatch.setattr(repo.checks, "cancel_run", tracked_cancel)

    real_push_force = git.push_force

    def push_and_pr_ci(root: Path, branch: str) -> None:
        real_push_force(root, branch)
        sha = git.head_sha(root)
        fake.push(_e2e.E2E_OWNER, _e2e.E2E_REPO, branch, outcome="success", sha=sha)
        fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, sha)
        for run_state in state.runs.values():
            if run_state.head_sha == sha:
                run_state.event = "pull_request"

    monkeypatch.setattr(git, "push_force", push_and_pr_ci)
    monkeypatch.setattr(_e2e, "_dev_forge", lambda k: (fake, "tok"))
    monkeypatch.setattr(_e2e, "_repo_labels", lambda k: frozenset(state.labels.keys()))
    monkeypatch.setattr(_e2e, "_pr_comments", lambda k, n: tuple(state.prs[n].comments))

    real_merge_now = repo.pr.merge_now

    def _seed_promoted_main(sha: str) -> None:
        from livery.workshop import _ci_context, _proved

        run_ctx = _ci_context.RunContext(
            kind, "77", "workflow_dispatch", "refs/heads/main"
        )
        orig_ctx = _ci_context.run_context
        _ci_context.run_context = lambda environ=None: run_ctx
        try:
            store = state_store(work)
            obs = _proved.Observation(
                step="test.pytest",
                target="packages/loop-echo",
                verdict=_proved.GREEN,
                fingerprint="fp-1",
                platform=_proved.Platform(os="Linux", image="img", python="3.14.0"),
                run="77",
                sha=sha,
                branch="main",
            )
            assert (
                _proved.write_observations(
                    work, [obs], base="main", leg="test-ubuntu-latest-3.14"
                )
                == ""
            )
            cov_series = _e2e_rows.COVERAGE_RECORD.series(
                "main", "test-ubuntu-latest-3.14"
            )
            assert (
                cov_series.put(
                    store,
                    {
                        "packages-loop-echo.json": {
                            "unit": "packages/loop-echo",
                            "run": "77",
                            "sha": sha,
                            "closure": "c1",
                            "when": "2026-12-20T00:00:00+00:00",
                        }
                    },
                    message="coverage: promote main",
                )
                == ""
            )
        finally:
            _ci_context.run_context = orig_ctx

    def mirrored_merge(
        number: int, *, title: str, message: str = "", expected_head: str = ""
    ) -> None:
        pr_state = state.prs[number]
        real_merge_now(
            number, title=title, message=message, expected_head=expected_head
        )
        squash_sha = squash_branch_to_origin_main(
            origin, pr_state.head_branch, title, message
        )
        state.branches["main"] = squash_sha
        if "[skip ci]" not in message.lower():
            main_tip_shas.append(squash_sha)
            _seed_promoted_main(squash_sha)

    monkeypatch.setattr(repo.pr, "merge_now", mirrored_merge)

    if kind == "gitlab":
        real_hold = repo.pr.merge_hold
        _gl_map = {"behind": "need_rebase", "dirty": "conflict"}
        monkeypatch.setattr(
            repo.pr, "merge_hold", lambda n: _gl_map.get(real_hold(n), real_hold(n))
        )

    real_drive = _e2e._drive_queue  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(
        _e2e,
        "_drive_queue",
        lambda *a, **kw: real_drive(*a, **{**kw, "interval": 0, "timeout": 120.0}),
    )

    def _run_batch_ci_on_origin() -> None:
        nonlocal phase_b_train2_hung
        refs = git.ls_remote(work, f"refs/heads/{QUEUE_BRANCH_PREFIX}*")
        for ref_name, tip_sha in refs.items():
            if tip_sha in seen_batch_shas:
                continue
            seen_batch_shas.add(tip_sha)
            branch = ref_name.removeprefix("refs/heads/")
            files = set(
                git_at(origin, "ls-tree", "-r", "--name-only", tip_sha).splitlines()
            )
            has_b1 = "packages/loop-echo/tests/test_queue_spec_b1.py" in files
            has_b2 = "packages/loop-echo/tests/test_queue_spec_b2_culprit.py" in files
            has_b3 = (
                "packages/loop-echo/tests/test_queue_spec_b3_downstream.py" in files
            )
            if not phase_b_train2_hung and has_b1 and has_b2 and has_b3:
                # Leave Phase B's initial Train #2 running while Train #1 fails so
                # cascade-cancel genuinely cancels its in-flight run!
                phase_b_train2_hung = True
                fake.push(
                    _e2e.E2E_OWNER,
                    _e2e.E2E_REPO,
                    branch,
                    outcome="hang",
                    sha=tip_sha,
                )
                continue
            outcome: Literal["success", "failure"] = (
                "failure" if (has_b1 and has_b2) else "success"
            )
            fake.push(
                _e2e.E2E_OWNER,
                _e2e.E2E_REPO,
                branch,
                outcome=outcome,
                sha=tip_sha,
            )
            fake.settle(_e2e.E2E_OWNER, _e2e.E2E_REPO, tip_sha)
            if outcome == "success":
                prov, prov_why = read_batch_provenance(work, branch)
                assert not prov_why and prov is not None
                tip_tree = git_at(origin, "rev-parse", f"{tip_sha}:")
                run_id = max(
                    (r.id for r in state.runs.values() if r.head_sha == tip_sha),
                    default=1,
                )
                err = stamp_batch_proved_trees(
                    work,
                    tip_tree=tip_tree,
                    member_trees=prov.expected_trees,
                    branch=branch,
                    run_id=str(run_id),
                    sha=tip_sha,
                    legs=("ubuntu-latest-3.14",),
                )
                assert not err

    def fake_loop_fm(root: Path, *args: str, **kw: object) -> int:
        if args[0] == "queue.add":
            assert args[1].startswith("--pr="), f"expected --pr=<N>, got {args}"
            repo.pr.add_labels(int(args[1].removeprefix("--pr=")), (_e2e.QUEUE_LABEL,))
            return 0
        if args[0] == "queue.tick":
            queue_tick(
                repo,
                mode="speculative",
                max_batch_size=2,
                max_speculative=2,
                batch_window_seconds=0,
                forge_kind=kind,
                root=root,
            )
            _run_batch_ci_on_origin()
            return 0
        raise AssertionError(f"unexpected _loop_fm call: {args}")

    monkeypatch.setattr(_e2e, "_loop_fm", fake_loop_fm)

    _e2e._prove_queue_speculative(work, kind)  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert f"queue-speculative: proven on {kind}" in out
    assert out.count("speculative overlap:") == 2
    assert len(cancelled_runs) >= 1
    # 4 non-[skip ci] main tips landed (a2, a4, b1, b3), all with zero
    # ci.yml/queue.yml push runs on main!
    assert len(main_tip_shas) == 4
    for sha in main_tip_shas:
        assert not [
            r
            for r in repo.checks.runs(head_sha=sha)
            if r.event == "push" and r.workflow.endswith(("ci.yml", "queue.yml"))
        ]
    for merged_num in (1, 2, 3, 4, 5, 7):
        assert state.prs[merged_num].merged is True
    assert state.prs[6].merged is False and state.prs[6].state == "closed"
    assert DEFAULT_LABEL not in state.prs[6].labels
