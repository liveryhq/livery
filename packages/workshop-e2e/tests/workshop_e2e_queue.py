"""The seeded workspace the merge queue's end-to-end tests drive."""

from __future__ import annotations

from pathlib import Path

from livery.workshop_e2e import _e2e, _e2e_rows
from workshop_e2e_speculative import git_at


def init_origin_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    """Create a bare origin repository and a cloned workspace seeded with main."""
    origin = tmp_path / "origin.git"
    work = tmp_path / _e2e.E2E_REPO
    git_at(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(origin))
    git_at(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "ci-e2e-loop"\nnamespace = "ci_e2e_loop"\n'
        'extensions = ["queue"]\n'
        'authors = [{ name = "A", email = "a@example.test" }]\n'
        '\n[forge]\nkind = "gitea"\nowner = "livery"\n'
        '\n[ci]\nmain-check = "never"\n',
        encoding="utf-8",
    )
    (work / "packages" / "loop-echo" / "tests").mkdir(parents=True)
    (work / "packages" / "loop-echo" / "workshop.toml").write_text(
        'name = "ci_e2e_loop-loop-echo"\n',
        encoding="utf-8",
    )
    (work / "packages" / "loop-echo" / "tests" / "test_seed.py").write_text(
        "def test_seed() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    git_at(work, "add", "-A")
    git_at(work, "commit", "-qm", "chore: seed loop workspace")
    git_at(work, "push", "-q", "-u", "origin", "main")
    return origin, work


def seed_promoted_main_refs(
    work: Path, sha: str, *, leg: str = "test-ubuntu-latest-3.14"
) -> None:
    """Write promoted ``proved/main/<leg>`` and coverage main refs."""
    from livery.workshop import _ci_context, _proved, state_store

    run = _ci_context.RunContext("gitea", "77", "workflow_dispatch", "refs/heads/main")
    orig_ctx = _ci_context.run_context
    _ci_context.run_context = lambda environ=None: run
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
        assert _proved.write_observations(work, [obs], base="main", leg=leg) == ""
        cov_series = _e2e_rows.COVERAGE_RECORD.series("main", leg)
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
