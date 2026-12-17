"""Dismiss stale reviews: GitHub and Gitea wire shapes and preservation."""

from __future__ import annotations

import json

from livery.forge import GiteaForge, GithubForge, RepoConfig
from livery.forge.testing import Cassette, Exchange, ReplayOpener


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


def test_github_writes_preserves_and_reads_dismiss_stale_reviews() -> None:
    base = "https://api.github.com"
    repo_url = f"{base}/repos/acme/ws"
    prot_url = f"{repo_url}/branches/main/protection"
    repo_info = {"default_branch": "main", "private": True}
    enabled_protection = {
        "required_status_checks": {"strict": False, "contexts": ["gate"]},
        "required_pull_request_reviews": {
            "required_approving_review_count": 1,
            "require_code_owner_reviews": True,
            "dismiss_stale_reviews": True,
        },
    }
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            # First configure: enable dismiss_stale_reviews=True.
            _exchange("GET", repo_url, 200, repo_info),
            _exchange("GET", prot_url, 404, {"message": "Branch not protected"}),
            _exchange(
                "PUT",
                prot_url,
                200,
                enabled_protection,
                request_body=json.dumps(
                    {
                        "required_status_checks": {
                            "strict": False,
                            "contexts": ["gate"],
                        },
                        "enforce_admins": True,
                        "required_pull_request_reviews": {
                            "required_approving_review_count": 1,
                            "require_code_owner_reviews": True,
                            "dismiss_stale_reviews": True,
                        },
                        "restrictions": None,
                    }
                ),
            ),
            # Read back.
            _exchange("GET", prot_url, 200, enabled_protection),
            # Partial configure omitting dismiss_stale_reviews preserves True.
            _exchange("GET", repo_url, 200, repo_info),
            _exchange("GET", prot_url, 200, enabled_protection),
            _exchange(
                "PUT",
                prot_url,
                200,
                enabled_protection,
                request_body=json.dumps(
                    {
                        "required_status_checks": {
                            "strict": False,
                            "contexts": ["gate"],
                        },
                        "enforce_admins": True,
                        "required_pull_request_reviews": {
                            "required_approving_review_count": 2,
                            "require_code_owner_reviews": True,
                            "dismiss_stale_reviews": True,
                        },
                        "restrictions": None,
                    }
                ),
            ),
            # Explicit dismiss_stale_reviews=False turns it off.
            _exchange("GET", repo_url, 200, repo_info),
            _exchange("GET", prot_url, 200, enabled_protection),
            _exchange(
                "PUT",
                prot_url,
                200,
                {},
                request_body=json.dumps(
                    {
                        "required_status_checks": {
                            "strict": False,
                            "contexts": ["gate"],
                        },
                        "enforce_admins": True,
                        "required_pull_request_reviews": {
                            "required_approving_review_count": 1,
                            "require_code_owner_reviews": True,
                            "dismiss_stale_reviews": False,
                        },
                        "restrictions": None,
                    }
                ),
            ),
        ]
    )
    opener = ReplayOpener(cassette, secrets=("dummy",))
    forge = GithubForge(base, token="dummy", opener=opener)
    assert forge.supports("dismiss_stale_reviews") is True
    repo = forge.repository("acme", "ws")
    repo.configure(
        RepoConfig(
            required_contexts=("gate",),
            min_approvals=1,
            require_codeowner_review=True,
            dismiss_stale_reviews=True,
        )
    )
    prot = repo.protection("main")
    assert prot is not None and prot.dismiss_stale_reviews is True
    repo.configure(RepoConfig(min_approvals=2))
    repo.configure(RepoConfig(dismiss_stale_reviews=False))
    opener.verify_exhausted()


def test_gitea_writes_and_reads_dismiss_stale_approvals() -> None:
    base = "http://gitea.local/api/v1"
    repo_url = f"{base}/repos/acme/ws"
    prot_url = f"{repo_url}/branch_protections/main"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange(
                "GET", repo_url, 200, {"default_branch": "main", "private": True}
            ),
            _exchange("GET", prot_url, 404, {}),
            _exchange(
                "POST",
                f"{repo_url}/branch_protections",
                201,
                {"branch_name": "main", "dismiss_stale_approvals": True},
                request_body=json.dumps(
                    {
                        "branch_name": "main",
                        "rule_name": "main",
                        "apply_to_admins": True,
                        "required_approvals": 1,
                        "dismiss_stale_approvals": True,
                    }
                ),
            ),
            _exchange(
                "GET",
                prot_url,
                200,
                {
                    "branch_name": "main",
                    "required_approvals": 1,
                    "block_on_official_review_requests": True,
                    "dismiss_stale_approvals": True,
                },
            ),
        ]
    )
    opener = ReplayOpener(cassette, secrets=("dummy",))
    forge = GiteaForge(base, token="dummy", opener=opener)
    assert forge.supports("dismiss_stale_reviews") is True
    repo = forge.repository("acme", "ws")
    repo.configure(RepoConfig(min_approvals=1, dismiss_stale_reviews=True))
    prot = repo.protection("main")
    assert prot is not None and prot.dismiss_stale_reviews is True
    opener.verify_exhausted()


def test_github_configure_preserves_zero_approval_pr_reviews() -> None:
    """Partial configure preserves 0-approval PR rules, and workflow perms read back."""
    base = "https://api.github.com"
    repo_url = f"{base}/repos/acme/ws"
    prot_url = f"{repo_url}/branches/main/protection"
    wf_perm_url = f"{repo_url}/actions/permissions/workflow"
    repo_info = {"default_branch": "main", "private": True}
    zero_approval_protection = {
        "required_status_checks": {"strict": False, "contexts": ["old-gate"]},
        "required_pull_request_reviews": {
            "required_approving_review_count": 0,
            "require_code_owner_reviews": True,
            "dismiss_stale_reviews": True,
        },
    }
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange("GET", repo_url, 200, repo_info),
            _exchange("GET", prot_url, 200, zero_approval_protection),
            _exchange(
                "PUT",
                prot_url,
                200,
                zero_approval_protection,
                request_body=json.dumps(
                    {
                        "required_status_checks": {
                            "strict": False,
                            "contexts": ["gate"],
                        },
                        "enforce_admins": True,
                        "required_pull_request_reviews": {
                            "required_approving_review_count": 0,
                            "require_code_owner_reviews": True,
                            "dismiss_stale_reviews": True,
                        },
                        "restrictions": None,
                    }
                ),
            ),
            _exchange(
                "GET", wf_perm_url, 200, {"default_workflow_permissions": "write"}
            ),
            _exchange(
                "GET", wf_perm_url, 200, {"default_workflow_permissions": "read"}
            ),
            _exchange("GET", wf_perm_url, 404, {"message": "Not Found"}),
        ]
    )
    opener = ReplayOpener(cassette, secrets=("dummy",))
    repo = GithubForge(base, token="dummy", opener=opener).repository("acme", "ws")
    repo.configure(RepoConfig(required_contexts=("gate",)))
    assert repo.default_workflow_permissions() == "write"
    assert repo.default_workflow_permissions() == "read"
    assert repo.default_workflow_permissions() == ""
    opener.verify_exhausted()
