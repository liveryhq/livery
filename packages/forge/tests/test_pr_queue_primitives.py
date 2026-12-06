"""Unit tests for ``PullRequests.remove_label`` and ``PullRequests.update_branch``."""

from __future__ import annotations

import json

import pytest

from livery.forge import (
    ForgeError,
    GiteaForge,
    GithubForge,
    GitlabForge,
    Label,
    Protection,
    RepoConfig,
)
from livery.forge.testing import Cassette, Exchange, FakeForge, ReplayOpener

_GH = "https://api.github.com"
_GL = "http://gl.invalid/api/v4"
_GT = "http://g.invalid/api/v1"


def _exchange(
    method: str,
    url: str,
    status: int,
    body: str,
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
        response_body=body,
    )


# --- GitHub ---------------------------------------------------------------


def test_github_remove_label_and_idempotent_404() -> None:
    url = f"{_GH}/repos/acme/ws/issues/5/labels/ci%3Aqueued"
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("DELETE", url, 200, "[]"),
                _exchange("DELETE", url, 404, '{"message": "Label does not exist"}'),
            ]
        )
    )
    pulls = GithubForge(_GH, token="t", opener=opener).repository("acme", "ws").pr
    pulls.remove_label(5, "ci:queued")
    pulls.remove_label(5, "ci:queued")  # 404 = idempotent no-op
    opener.verify_exhausted()


def test_github_update_branch_happy_conflict_and_other_errors() -> None:
    url = f"{_GH}/repos/acme/ws/pulls/5/update-branch"
    opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "PUT",
                    url,
                    202,
                    '{"message": "Updating pull request branch."}',
                    request_body="{}",
                ),
                _exchange(
                    "PUT",
                    url,
                    422,
                    '{"message": "merge conflict between base and head"}',
                    request_body="{}",
                ),
                _exchange(
                    "PUT",
                    url,
                    422,
                    '{"message": "expected head sha was invalid"}',
                    request_body="{}",
                ),
                _exchange(
                    "PUT",
                    url,
                    404,
                    '{"message": "Not Found"}',
                    request_body="{}",
                ),
            ]
        )
    )
    pulls = GithubForge(_GH, token="t", opener=opener).repository("acme", "ws").pr
    pulls.update_branch(5)
    with pytest.raises(ForgeError, match="merge conflict") as conflict:
        pulls.update_branch(5)
    assert conflict.value.status == 409
    with pytest.raises(ForgeError, match="expected head sha") as other:
        pulls.update_branch(5)
    assert other.value.status == 422
    with pytest.raises(ForgeError) as missing:
        pulls.update_branch(5)
    assert missing.value.status == 404
    opener.verify_exhausted()


# --- GitLab ---------------------------------------------------------------


def test_gitlab_remove_label_and_missing_mr() -> None:
    url = f"{_GL}/projects/acme%2Fws/merge_requests/5"
    body = json.dumps({"remove_labels": "ci:queued"})
    opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "PUT", url, 200, '{"iid": 5, "labels": []}', request_body=body
                ),
                _exchange(
                    "PUT", url, 404, '{"message": "404 Not found"}', request_body=body
                ),
            ]
        )
    )
    pulls = GitlabForge(_GL, token="t", opener=opener).repository("acme", "ws").pr
    pulls.remove_label(5, "ci:queued")
    with pytest.raises(ForgeError) as missing:
        pulls.remove_label(5, "ci:queued")
    assert missing.value.status == 404
    opener.verify_exhausted()


def test_gitlab_update_branch_happy_and_conflict_shapes() -> None:
    url = f"{_GL}/projects/acme%2Fws/merge_requests/5/rebase"
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("PUT", url, 202, '{"rebase_in_progress": true}'),
                _exchange("PUT", url, 409, '{"message": "Branch cannot be rebased"}'),
                _exchange(
                    "PUT",
                    url,
                    422,
                    '{"message": "Rebase failed: merge conflict"}',
                ),
                _exchange(
                    "PUT",
                    url,
                    422,
                    '{"message": "Invalid state"}',
                ),
                _exchange(
                    "PUT",
                    url,
                    202,
                    json.dumps(
                        {
                            "rebase_in_progress": False,
                            "merge_error": "Rebase failed locally",
                        }
                    ),
                ),
            ]
        )
    )
    pulls = GitlabForge(_GL, token="t", opener=opener).repository("acme", "ws").pr
    pulls.update_branch(5)
    with pytest.raises(ForgeError, match="cannot be rebased") as conflict_409:
        pulls.update_branch(5)
    assert conflict_409.value.status == 409
    with pytest.raises(ForgeError, match="merge conflict") as conflict_422:
        pulls.update_branch(5)
    assert conflict_422.value.status == 409
    with pytest.raises(ForgeError, match="Invalid state") as other_422:
        pulls.update_branch(5)
    assert other_422.value.status == 422
    with pytest.raises(ForgeError, match="Rebase failed locally") as merge_err:
        pulls.update_branch(5)
    assert merge_err.value.status == 409
    opener.verify_exhausted()


# --- Gitea ----------------------------------------------------------------


def test_gitea_remove_label_resolves_id_and_is_idempotent() -> None:
    labels_url = f"{_GT}/repos/acme/ws/labels?page=1&limit=50"
    delete_url = f"{_GT}/repos/acme/ws/issues/5/labels/7"
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", labels_url, 200, '[{"id": 7, "name": "ci:queued"}]'),
                _exchange("DELETE", delete_url, 204, ""),
                # Second removal: label exists in repo, not on issue -> 404 no-op.
                _exchange("GET", labels_url, 200, '[{"id": 7, "name": "ci:queued"}]'),
                _exchange("DELETE", delete_url, 404, '{"message": "label not found"}'),
                # Unknown label: skips DELETE altogether.
                _exchange("GET", labels_url, 200, '[{"id": 7, "name": "ci:queued"}]'),
            ]
        )
    )
    pulls = GiteaForge(_GT, token="t", opener=opener).repository("acme", "ws").pr
    pulls.remove_label(5, "ci:queued")
    pulls.remove_label(5, "ci:queued")
    pulls.remove_label(5, "unknown-label")
    opener.verify_exhausted()


def test_gitea_update_branch_happy_and_conflict() -> None:
    url = f"{_GT}/repos/acme/ws/pulls/5/update"
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("POST", url, 200, "{}"),
                _exchange("POST", url, 409, '{"message": "merge conflict"}'),
                _exchange(
                    "POST",
                    url,
                    422,
                    '{"message": "Pull request has merge conflicts"}',
                ),
                _exchange("POST", url, 422, '{"message": "Invalid merge style"}'),
            ]
        )
    )
    pulls = GiteaForge(_GT, token="t", opener=opener).repository("acme", "ws").pr
    pulls.update_branch(5)
    with pytest.raises(ForgeError, match="merge conflict") as conflict_409:
        pulls.update_branch(5)
    assert conflict_409.value.status == 409
    with pytest.raises(ForgeError, match="merge conflicts") as conflict_422:
        pulls.update_branch(5)
    assert conflict_422.value.status == 409
    with pytest.raises(ForgeError, match="Invalid merge style") as other_422:
        pulls.update_branch(5)
    assert other_422.value.status == 422
    opener.verify_exhausted()


# --- FakeForge ------------------------------------------------------------


def test_fake_remove_label_and_update_branch_behaviour() -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws")
    repo.configure(RepoConfig(labels=(Label(name="ci:queued", color="0e8a16"),)))
    sha = fake.push("acme", "ws", "feat/a")
    fake.settle("acme", "ws", sha)
    pr = repo.pr.open("feat/a", "main", "feat: a", "")

    # remove_label: removes present label, idempotent when absent, 404 on missing PR.
    repo.pr.add_labels(pr.number, ("ci:queued",))
    repo.pr.remove_label(pr.number, "ci:queued")
    fetched = repo.pr.get(pr.number)
    assert fetched is not None and fetched.labels == ()
    repo.pr.remove_label(pr.number, "ci:queued")
    repo.pr.remove_label(pr.number, "not-in-repo")
    with pytest.raises(ForgeError) as missing:
        repo.pr.remove_label(999, "ci:queued")
    assert missing.value.status == 404

    # Up-to-date update_branch is a no-op (keeps head_sha).
    assert repo.pr.merge_hold(pr.number) == ""
    repo.pr.update_branch(pr.number)
    still = repo.pr.get(pr.number)
    assert still is not None and still.head_sha == sha

    # Move main forward -> PR reads behind; block_on_outdated refuses merge_now.
    fake.push("acme", "ws", "main")
    assert repo.pr.merge_hold(pr.number) == "behind"
    fake.set_protection("acme", "ws", "main", Protection(block_on_outdated=True))
    with pytest.raises(ForgeError, match="behind") as behind_err:
        repo.pr.merge_now(pr.number, title=pr.title)
    assert behind_err.value.status == 405

    # update_branch advances head_sha, clears behind hold, and queues CI.
    repo.pr.update_branch(pr.number)
    updated = repo.pr.get(pr.number)
    assert updated is not None and updated.head_sha != sha
    assert repo.pr.merge_hold(pr.number) == ""
    assert repo.checks.status(updated.head_sha).state == "pending"

    # Conflict refuses both update_branch and merge_now with 409, and publishes hold.
    fake.set_conflict("acme", "ws", pr.number, True)
    assert repo.pr.merge_hold(pr.number) == "conflict"
    with pytest.raises(ForgeError, match="conflict") as upd_conflict:
        repo.pr.update_branch(pr.number)
    assert upd_conflict.value.status == 409
    with pytest.raises(ForgeError, match="conflict") as merge_conflict:
        repo.pr.merge_now(pr.number, title=pr.title)
    assert merge_conflict.value.status == 409

    # Explicit hold override and closed PR refusal.
    fake.set_conflict("acme", "ws", pr.number, False)
    fake.set_merge_hold("acme", "ws", pr.number, "not_approved")
    assert repo.pr.merge_hold(pr.number) == "not_approved"
    repo.pr.close(pr.number)
    with pytest.raises(ForgeError, match="not open") as closed_err:
        repo.pr.update_branch(pr.number)
    assert closed_err.value.status == 405
    with pytest.raises(ForgeError) as missing_upd:
        repo.pr.update_branch(999)
    assert missing_upd.value.status == 404
