"""Phase P4 regression tests for GitHub pagination, check-run dedup, and FakeForge."""

from __future__ import annotations

import json

import pytest

from livery.forge import (
    CombinedStatus,
    ForgeError,
    GithubForge,
    Job,
    RepoConfig,
)
from livery.forge._http import PAGE_CAP
from livery.forge.testing import Cassette, Exchange, FakeForge, ReplayOpener


def _exchange(
    method: str,
    url: str,
    status: int,
    body: object,
    *,
    request_body: str = "",
) -> Exchange:
    return Exchange(
        method=method,
        url=url,
        request_body=request_body,
        status=status,
        reason="",
        content_type="application/json",
        response_body=json.dumps(body),
    )


def _gh_repo(exchanges: list[Exchange]) -> tuple[ReplayOpener, GithubForge]:
    opener = ReplayOpener(Cassette(exchanges), secrets=("dummy",))
    forge = GithubForge("https://api.github.com", token="dummy", opener=opener)
    return opener, forge


def test_github_status_paginates_check_runs_and_statuses_and_refuses_truncation() -> (
    None
):
    """_GithubChecks.status paginates both endpoints and refuses truncated listings."""
    base = "https://api.github.com/repos/acme/ws"
    sha = "a" * 40
    empty_status = _exchange(
        "GET",
        f"{base}/commits/{sha}/status?per_page=100&page=1",
        200,
        {"state": "pending", "statuses": [], "total_count": 0},
    )

    # 1. Failing 31st check run on page 2 (server returns 30 on page 1, total_count=31).
    page1_green_30 = [
        {"id": i, "name": f"check-{i}", "status": "completed", "conclusion": "success"}
        for i in range(1, 31)
    ]
    opener, forge = _gh_repo(
        [
            empty_status,
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=1",
                200,
                {"total_count": 31, "check_runs": page1_green_30},
            ),
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=2",
                200,
                {
                    "total_count": 31,
                    "check_runs": [
                        {
                            "id": 31,
                            "name": "check-31",
                            "status": "completed",
                            "conclusion": "failure",
                        }
                    ],
                },
            ),
        ]
    )
    verdict = forge.repository("acme", "ws").checks.status(sha)
    assert verdict == CombinedStatus(state="failure", contexts=31)
    opener.verify_exhausted()

    # 2. Pending 31st check run on page 2 yields pending.
    opener2, forge2 = _gh_repo(
        [
            empty_status,
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=1",
                200,
                {"total_count": 31, "check_runs": page1_green_30},
            ),
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=2",
                200,
                {
                    "total_count": 31,
                    "check_runs": [
                        {
                            "id": 31,
                            "name": "check-31",
                            "status": "in_progress",
                            "conclusion": None,
                        }
                    ],
                },
            ),
        ]
    )
    assert forge2.repository("acme", "ws").checks.status(sha) == CombinedStatus(
        state="pending", contexts=31
    )
    opener2.verify_exhausted()

    # 3. 101st commit status on page 2 (100 green on page 1, 1 pending on page 2).
    page1_statuses_100 = [
        {"context": f"ctx-{i}", "state": "success"} for i in range(1, 101)
    ]
    empty_runs = _exchange(
        "GET",
        f"{base}/commits/{sha}/check-runs?per_page=100&page=1",
        200,
        {"total_count": 0, "check_runs": []},
    )
    opener3, forge3 = _gh_repo(
        [
            _exchange(
                "GET",
                f"{base}/commits/{sha}/status?per_page=100&page=1",
                200,
                {
                    "state": "pending",
                    "statuses": page1_statuses_100,
                    "total_count": 101,
                },
            ),
            _exchange(
                "GET",
                f"{base}/commits/{sha}/status?per_page=100&page=2",
                200,
                {
                    "state": "pending",
                    "statuses": [{"context": "ctx-101", "state": "pending"}],
                    "total_count": 101,
                },
            ),
            empty_runs,
        ]
    )
    assert forge3.repository("acme", "ws").checks.status(sha) == CombinedStatus(
        state="pending", contexts=101
    )
    opener3.verify_exhausted()

    # 4. Failing commit status on page 2 yields failure even when page 1 was green.
    opener4, forge4 = _gh_repo(
        [
            _exchange(
                "GET",
                f"{base}/commits/{sha}/status?per_page=100&page=1",
                200,
                {
                    "state": "failure",
                    "statuses": page1_statuses_100,
                    "total_count": 101,
                },
            ),
            _exchange(
                "GET",
                f"{base}/commits/{sha}/status?per_page=100&page=2",
                200,
                {
                    "state": "failure",
                    "statuses": [{"context": "ctx-101", "state": "error"}],
                    "total_count": 101,
                },
            ),
            empty_runs,
        ]
    )
    assert forge4.repository("acme", "ws").checks.status(sha) == CombinedStatus(
        state="failure", contexts=101
    )
    opener4.verify_exhausted()

    # 5. Truncated listing (server stops with empty page below total_count) raises.
    opener5, forge5 = _gh_repo(
        [
            empty_status,
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=1",
                200,
                {"total_count": 150, "check_runs": page1_green_30},
            ),
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=2",
                200,
                {"total_count": 150, "check_runs": []},
            ),
        ]
    )
    with pytest.raises(ForgeError, match="truncated"):
        forge5.repository("acme", "ws").checks.status(sha)
    opener5.verify_exhausted()

    # 6. Exhausting PAGE_CAP while total_count says more remain raises ForgeError.
    cap_exchanges = [empty_status]
    full_page = [
        {"id": i, "name": f"c-{i}", "status": "completed", "conclusion": "success"}
        for i in range(1, 101)
    ]
    for page in range(1, PAGE_CAP + 1):
        cap_exchanges.append(
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page={page}",
                200,
                {"total_count": (PAGE_CAP + 1) * 100, "check_runs": full_page},
            )
        )
    opener6, forge6 = _gh_repo(cap_exchanges)
    with pytest.raises(ForgeError, match=f"across {PAGE_CAP} pages"):
        forge6.repository("acme", "ws").checks.status(sha)
    opener6.verify_exhausted()


def test_github_status_deduplicates_check_runs_by_newest_id() -> None:
    """Newer check-run ID for the same name supersedes an older failed attempt."""
    base = "https://api.github.com/repos/acme/ws"
    sha = "b" * 40
    empty_status = _exchange(
        "GET",
        f"{base}/commits/{sha}/status?per_page=100&page=1",
        200,
        {"state": "pending", "statuses": [], "total_count": 0},
    )

    # 1. Newer green check run (id=200) supersedes older failed check run (id=100),
    # even when the newer run arrives on page 1 and the older one on page 2.
    opener, forge = _gh_repo(
        [
            empty_status,
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=1",
                200,
                {
                    "total_count": 2,
                    "check_runs": [
                        {
                            "id": 200,
                            "name": "gate",
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ],
                },
            ),
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=2",
                200,
                {
                    "total_count": 2,
                    "check_runs": [
                        {
                            "id": 100,
                            "name": "gate",
                            "status": "completed",
                            "conclusion": "failure",
                        }
                    ],
                },
            ),
        ]
    )
    assert forge.repository("acme", "ws").checks.status(sha) == CombinedStatus(
        state="success", contexts=1
    )
    opener.verify_exhausted()

    # 2. Newer in-progress rerun supersedes older failure -> pending.
    opener2, forge2 = _gh_repo(
        [
            empty_status,
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=1",
                200,
                {
                    "total_count": 2,
                    "check_runs": [
                        {
                            "id": 100,
                            "name": "gate",
                            "status": "completed",
                            "conclusion": "failure",
                        },
                        {
                            "id": 201,
                            "name": "gate",
                            "status": "in_progress",
                            "conclusion": None,
                        },
                    ],
                },
            ),
        ]
    )
    assert forge2.repository("acme", "ws").checks.status(sha) == CombinedStatus(
        state="pending", contexts=1
    )
    opener2.verify_exhausted()

    # 3. A newer skipped attempt is not a verdict, so it never hides an older
    # failure (a later `labeled` event files skipped runs for the same commit);
    # anonymous rows stay distinct.
    opener3, forge3 = _gh_repo(
        [
            empty_status,
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=1",
                200,
                {
                    "total_count": 4,
                    "check_runs": [
                        {
                            "id": 10,
                            "name": "docs",
                            "status": "completed",
                            "conclusion": "failure",
                        },
                        {
                            "id": 20,
                            "name": "docs",
                            "status": "completed",
                            "conclusion": "skipped",
                        },
                        {"status": "completed", "conclusion": "success"},
                        {"status": "completed", "conclusion": "success"},
                    ],
                },
            ),
        ]
    )
    assert forge3.repository("acme", "ws").checks.status(sha) == CombinedStatus(
        state="failure", contexts=3
    )
    opener3.verify_exhausted()

    # 4. A newer skipped attempt leaves an older green verdict standing (the
    # `labeled`-event run that skips every job must not turn `gate` into none).
    opener4, forge4 = _gh_repo(
        [
            empty_status,
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=1",
                200,
                {
                    "total_count": 2,
                    "check_runs": [
                        {
                            "id": 30,
                            "name": "gate",
                            "status": "completed",
                            "conclusion": "success",
                        },
                        {
                            "id": 40,
                            "name": "gate",
                            "status": "completed",
                            "conclusion": "skipped",
                        },
                    ],
                },
            ),
        ]
    )
    assert forge4.repository("acme", "ws").checks.status(sha) == CombinedStatus(
        state="success", contexts=1
    )
    opener4.verify_exhausted()

    # 5. Only skipped attempts is still no verdict at all.
    opener5, forge5 = _gh_repo(
        [
            empty_status,
            _exchange(
                "GET",
                f"{base}/commits/{sha}/check-runs?per_page=100&page=1",
                200,
                {
                    "total_count": 1,
                    "check_runs": [
                        {
                            "id": 50,
                            "name": "gate",
                            "status": "completed",
                            "conclusion": "skipped",
                        }
                    ],
                },
            ),
        ]
    )
    assert forge5.repository("acme", "ws").checks.status(sha) == CombinedStatus(
        state="none", contexts=0
    )
    opener5.verify_exhausted()


def test_github_remaining_six_reads_paginate_without_truncation() -> None:
    """Assets, reviews, timeline, environments, secrets, and rulesets all paginate."""
    base = "https://api.github.com/repos/acme/ws"

    # 1. Release assets: 101 assets across 2 pages (assets, download, upload).
    rel_payload = {
        "id": 77,
        "tag_name": "v1.0.0",
        "name": "v1.0.0",
        "body": "",
        "prerelease": False,
        "html_url": "https://github.com/acme/ws/releases/tag/v1.0.0",
    }
    assets_p1 = [
        {
            "id": i,
            "name": f"asset-{i:03d}.whl",
            "browser_download_url": f"https://example.invalid/{i}",
            "size": 10,
        }
        for i in range(1, 101)
    ]
    assets_p2 = [
        {
            "id": 101,
            "name": "asset-101.whl",
            "browser_download_url": "https://example.invalid/101",
            "size": 12,
        }
    ]
    opener_assets, forge_assets = _gh_repo(
        [
            # assets()
            _exchange("GET", f"{base}/releases/tags/v1.0.0", 200, rel_payload),
            _exchange(
                "GET", f"{base}/releases/77/assets?per_page=100&page=1", 200, assets_p1
            ),
            _exchange(
                "GET", f"{base}/releases/77/assets?per_page=100&page=2", 200, assets_p2
            ),
            # download_asset() for 31st and 101st asset
            _exchange("GET", f"{base}/releases/tags/v1.0.0", 200, rel_payload),
            _exchange(
                "GET", f"{base}/releases/77/assets?per_page=100&page=1", 200, assets_p1
            ),
            _exchange(
                "GET", f"{base}/releases/77/assets?per_page=100&page=2", 200, assets_p2
            ),
            Exchange(
                method="GET",
                url=f"{base}/releases/assets/101",
                request_body="",
                status=200,
                reason="OK",
                content_type="application/octet-stream",
                response_body="payload-101",
            ),
            # upload_asset() detects collision with 101st asset on page 2 -> 409
            _exchange("GET", f"{base}/releases/tags/v1.0.0", 200, rel_payload),
            _exchange(
                "GET", f"{base}/releases/77/assets?per_page=100&page=1", 200, assets_p1
            ),
            _exchange(
                "GET", f"{base}/releases/77/assets?per_page=100&page=2", 200, assets_p2
            ),
        ]
    )
    rel_repo = forge_assets.repository("acme", "ws")
    found_assets = rel_repo.release.assets("v1.0.0")
    assert len(found_assets) == 101
    assert found_assets[30].name == "asset-031.whl"
    assert found_assets[100].name == "asset-101.whl"
    assert rel_repo.release.download_asset("v1.0.0", "asset-101.whl") == b"payload-101"
    with pytest.raises(ForgeError) as dup_err:
        rel_repo.release.upload_asset("v1.0.0", "asset-101.whl", b"x")
    assert dup_err.value.status == 409
    opener_assets.verify_exhausted()

    # 2. PR reviews: 101 reviews across 2 pages.
    reviews_p1 = [
        {"user": {"login": f"rev-{i}"}, "state": "COMMENTED"} for i in range(1, 101)
    ]
    reviews_p2 = [{"user": {"login": "approver-101"}, "state": "APPROVED"}]
    opener_rev, forge_rev = _gh_repo(
        [
            _exchange(
                "GET", f"{base}/pulls/5/reviews?per_page=100&page=1", 200, reviews_p1
            ),
            _exchange(
                "GET", f"{base}/pulls/5/reviews?per_page=100&page=2", 200, reviews_p2
            ),
        ]
    )
    reviews = forge_rev.repository("acme", "ws").pr.reviews(5)
    assert len(reviews) == 101
    assert reviews[-1].author == "approver-101"
    assert reviews[-1].state == "approved"
    opener_rev.verify_exhausted()

    # 3. PR timeline (schedule_events): 101 events across 2 pages.
    timeline_p1 = [{"event": "committed"} for _ in range(100)]
    timeline_p2 = [
        {
            "event": "auto_squash_enabled",
            "actor": {"login": "willemkokke"},
            "created_at": "2026-12-18T10:00:00Z",
        }
    ]
    opener_tl, forge_tl = _gh_repo(
        [
            _exchange(
                "GET", f"{base}/issues/5/timeline?per_page=100&page=1", 200, timeline_p1
            ),
            _exchange(
                "GET", f"{base}/issues/5/timeline?per_page=100&page=2", 200, timeline_p2
            ),
        ]
    )
    events = forge_tl.repository("acme", "ws").pr.schedule_events(5)
    assert len(events) == 1
    assert events[0].kind == "scheduled"
    assert events[0].actor == "willemkokke"
    opener_tl.verify_exhausted()

    # 4. Environments: 31st environment on page 2 (30 + 1 with total_count=31).
    envs_p1 = [
        {"name": f"env-{i:02d}", "deployment_branch_policy": None} for i in range(1, 31)
    ]
    envs_p2 = [
        {
            "name": "env-31",
            "deployment_branch_policy": {"protected_branches": True},
        }
    ]
    opener_env, forge_env = _gh_repo(
        [
            _exchange(
                "GET",
                f"{base}/environments?per_page=100&page=1",
                200,
                {"total_count": 31, "environments": envs_p1},
            ),
            _exchange(
                "GET",
                f"{base}/environments?per_page=100&page=2",
                200,
                {"total_count": 31, "environments": envs_p2},
            ),
        ]
    )
    envs = forge_env.repository("acme", "ws").environments()
    assert len(envs) == 31
    assert envs[30].name == "env-31"
    assert envs[30].protected_branches_only is True
    opener_env.verify_exhausted()

    # 5. Secrets (repo & environment scope): 31st secret on page 2.
    secrets_p1 = [{"name": f"SEC_{i:02d}"} for i in range(1, 31)]
    secrets_p2 = [{"name": "SEC_31"}]
    opener_sec, forge_sec = _gh_repo(
        [
            _exchange(
                "GET",
                f"{base}/actions/secrets?per_page=100&page=1",
                200,
                {"total_count": 31, "secrets": secrets_p1},
            ),
            _exchange(
                "GET",
                f"{base}/actions/secrets?per_page=100&page=2",
                200,
                {"total_count": 31, "secrets": secrets_p2},
            ),
            _exchange(
                "GET",
                f"{base}/environments/pypi",
                200,
                {
                    "name": "pypi",
                    "deployment_branch_policy": {"protected_branches": True},
                },
            ),
            _exchange(
                "GET",
                f"{base}/environments/pypi/secrets?per_page=100&page=1",
                200,
                {"total_count": 31, "secrets": secrets_p1},
            ),
            _exchange(
                "GET",
                f"{base}/environments/pypi/secrets?per_page=100&page=2",
                200,
                {"total_count": 31, "secrets": secrets_p2},
            ),
        ]
    )
    sec_repo = forge_sec.repository("acme", "ws")
    repo_secrets = sec_repo.secret_names()
    assert len(repo_secrets) == 31
    assert repo_secrets[30].name == "SEC_31"
    env_secrets = sec_repo.secret_names(environment="pypi")
    assert len(env_secrets) == 31
    assert env_secrets[30].name == "SEC_31"
    assert env_secrets[30].protected is True
    opener_sec.verify_exhausted()

    # 6. Rulesets: existing tag ruleset on page 2 (101st) is updated in place via PUT.
    rulesets_p1 = [{"id": i, "name": f"rule-{i:03d}"} for i in range(1, 101)]
    rulesets_p2 = [{"id": 999, "name": "workshop-protected-tags"}]
    expected_put = {
        "name": "workshop-protected-tags",
        "target": "tag",
        "enforcement": "active",
        "conditions": {
            "ref_name": {"include": ["refs/tags/v*"], "exclude": []},
        },
        "rules": [
            {"type": "deletion"},
            {"type": "update"},
            {"type": "non_fast_forward"},
        ],
    }
    opener_rs, forge_rs = _gh_repo(
        [
            _exchange("GET", f"{base}/rulesets?per_page=100&page=1", 200, rulesets_p1),
            _exchange("GET", f"{base}/rulesets?per_page=100&page=2", 200, rulesets_p2),
            _exchange(
                "PUT",
                f"{base}/rulesets/999",
                200,
                {"id": 999},
                request_body=json.dumps(expected_put),
            ),
        ]
    )
    forge_rs.repository("acme", "ws").configure(
        RepoConfig(protected_tag_patterns=("v*",))
    )
    opener_rs.verify_exhausted()


def test_fake_forge_set_run_jobs_and_add_workflow_run() -> None:
    """FakeForge supports per-run job overrides and multi-workflow runs cleanly."""
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws")
    sha = fake.push("acme", "ws", "feat/demo", outcome="success")
    fake.start_runs("acme", "ws", sha)
    run = repo.checks.runs(head_sha=sha)[0]

    # legs-only job override makes CombinedStatus read success while run is running.
    fake.set_run_jobs(
        "acme",
        "ws",
        run.id,
        (
            Job(id=10, name="legs", status="completed", conclusion="success"),
            Job(id=11, name="docs", status="completed", conclusion="skipped"),
        ),
    )
    assert repo.checks.status(sha) == CombinedStatus(state="success", contexts=1)
    assert [j.name for j in repo.checks.jobs(run.id)] == ["legs", "docs"]

    # Settle clears custom jobs back to the default settled gate job.
    fake.settle("acme", "ws", sha)
    assert [j.name for j in repo.checks.jobs(run.id)] == ["gate"]

    # Adding a failing non-required workflow turns CombinedStatus to failure.
    extra_id = fake.add_workflow_run(
        "acme",
        "ws",
        sha,
        workflow="advisory.yml",
        status="completed",
        conclusion="failure",
        jobs=(Job(id=20, name="advisory", status="completed", conclusion="failure"),),
    )
    assert extra_id != run.id
    assert repo.checks.status(sha) == CombinedStatus(state="failure", contexts=2)
