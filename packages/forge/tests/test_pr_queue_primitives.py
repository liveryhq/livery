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


def test_gitea_update_branch_absorbs_500_already_up_to_date() -> None:
    """Gitea 500 naming 'is up to date' absorbs as no-op; other 500s raise."""
    url = f"{_GT}/repos/acme/ws/pulls/10/update"
    opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "POST",
                    url,
                    500,
                    '{"message":"HeadBranch of PR 10 is up to date","url":"http://gitea:3000/api/swagger"}',
                ),
                _exchange("POST", url, 500, '{"message":"internal database failure"}'),
            ]
        )
    )
    pulls = GiteaForge(_GT, token="t", opener=opener).repository("acme", "ws").pr
    pulls.update_branch(10)
    with pytest.raises(ForgeError, match="internal database failure") as real_500:
        pulls.update_branch(10)
    assert real_500.value.status == 500
    opener.verify_exhausted()


def test_gitea_merge_now_absorbs_500_already_merged() -> None:
    """Gitea 500 on a concurrent merge race absorbs only once PR reads merged."""
    merge_url = f"{_GT}/repos/acme/ws/pulls/3/merge"
    get_url = f"{_GT}/repos/acme/ws/pulls/3"
    merged_body = (
        '{"number": 3, "state": "closed", "merged": true,'
        ' "title": "t", "body": "", "draft": false,'
        ' "head": {"ref": "feat/a", "sha": "1111111111111111111111111111111111111111"},'
        ' "base": {"ref": "main"}, "labels": []}'
    )
    open_body = (
        '{"number": 3, "state": "open", "merged": false,'
        ' "title": "t", "body": "", "draft": false,'
        ' "head": {"ref": "feat/a", "sha": "1111111111111111111111111111111111111111"},'
        ' "base": {"ref": "main"}, "labels": []}'
    )
    merge_req = '{"Do": "squash", "merge_title_field": "t", "merge_message_field": ""}'
    opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "POST",
                    merge_url,
                    500,
                    '{"message":"PullRequest[3] already merged"}',
                    request_body=merge_req,
                ),
                _exchange("GET", get_url, 200, merged_body),
                _exchange(
                    "POST",
                    merge_url,
                    500,
                    '{"message":"internal database failure"}',
                    request_body=merge_req,
                ),
                _exchange("GET", get_url, 200, open_body),
            ]
        )
    )
    pulls = GiteaForge(_GT, token="t", opener=opener).repository("acme", "ws").pr
    pulls.merge_now(3, title="t")
    with pytest.raises(ForgeError, match="internal database failure") as real_500:
        pulls.merge_now(3, title="t")
    assert real_500.value.status == 500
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


# --- expected_head pinning on merge_now (mismatch refusal tested FIRST) ----


def test_fake_merge_now_expected_head_refuses_mismatch_then_merges() -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws")
    sha = fake.push("acme", "ws", "feat/pin")
    fake.settle("acme", "ws", sha)
    pr = repo.pr.open("feat/pin", "main", "feat: pin", "")

    # Mismatch refusal FIRST: stale SHA raises 409 and leaves PR open.
    with pytest.raises(ForgeError, match="does not match expected") as mismatch:
        repo.pr.merge_now(pr.number, title=pr.title, expected_head="0" * 40)
    assert mismatch.value.status == 409
    still_open = repo.pr.get(pr.number)
    assert still_open is not None and not still_open.merged

    # Matching expected_head merges cleanly.
    repo.pr.merge_now(pr.number, title=pr.title, expected_head=sha)
    merged = repo.pr.get(pr.number)
    assert merged is not None and merged.merged


def test_github_merge_now_pins_expected_head_and_refuses_mismatch() -> None:
    url = f"{_GH}/repos/acme/ws/pulls/5/merge"
    stale_body = json.dumps(
        {
            "merge_method": "squash",
            "commit_title": "feat: pin",
            "commit_message": "",
            "sha": "stale111",
        }
    )
    good_body = json.dumps(
        {
            "merge_method": "squash",
            "commit_title": "feat: pin",
            "commit_message": "",
            "sha": "good222",
        }
    )
    unpinned_body = json.dumps(
        {
            "merge_method": "squash",
            "commit_title": "feat: pin",
            "commit_message": "",
        }
    )
    opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "PUT",
                    url,
                    409,
                    '{"message": "Head branch was modified.'
                    ' Review and try the merge again."}',
                    request_body=stale_body,
                ),
                _exchange(
                    "PUT",
                    url,
                    200,
                    '{"sha": "merged333", "merged": true}',
                    request_body=good_body,
                ),
                _exchange(
                    "PUT",
                    url,
                    200,
                    '{"sha": "merged444", "merged": true}',
                    request_body=unpinned_body,
                ),
            ]
        )
    )
    pulls = GithubForge(_GH, token="t", opener=opener).repository("acme", "ws").pr
    # Mismatch refusal FIRST.
    with pytest.raises(ForgeError, match="Head branch was modified") as mismatch:
        pulls.merge_now(5, title="feat: pin", expected_head="stale111")
    assert mismatch.value.status == 409
    # Matching expected_head sends "sha" and succeeds.
    pulls.merge_now(5, title="feat: pin", expected_head="good222")
    # Omitted expected_head omits "sha".
    pulls.merge_now(5, title="feat: pin")
    opener.verify_exhausted()


def test_gitlab_merge_now_pins_expected_head_and_refuses_mismatch() -> None:
    proj_url = f"{_GL}/projects/acme%2Fws"
    mr_url = f"{_GL}/projects/acme%2Fws/merge_requests/5"
    merge_url = f"{mr_url}/merge"
    stale_body = json.dumps(
        {
            "sha": "stale111",
            "squash": True,
            "squash_commit_message": "feat: pin",
            "should_remove_source_branch": True,
        }
    )
    good_body = json.dumps(
        {
            "sha": "good222",
            "squash": True,
            "squash_commit_message": "feat: pin",
            "should_remove_source_branch": True,
        }
    )
    fallback_body = json.dumps(
        {
            "sha": "fetched333",
            "squash": True,
            "squash_commit_message": "feat: pin",
            "should_remove_source_branch": True,
        }
    )
    mr_payload = json.dumps(
        {
            "iid": 5,
            "title": "feat: pin",
            "description": "",
            "state": "opened",
            "source_branch": "feat/pin",
            "target_branch": "main",
            "sha": "fetched333",
            "web_url": "http://gl.invalid/acme/ws/-/merge_requests/5",
        }
    )
    opener = ReplayOpener(
        Cassette(
            [
                # Mismatch refusal FIRST: expected_head sent directly (no extra MR GET).
                _exchange(
                    "GET", proj_url, 200, '{"remove_source_branch_after_merge": true}'
                ),
                _exchange(
                    "PUT",
                    merge_url,
                    409,
                    '{"message": "SHA does not match HEAD of source branch"}',
                    request_body=stale_body,
                ),
                # Matching expected_head succeeds directly.
                _exchange(
                    "GET", proj_url, 200, '{"remove_source_branch_after_merge": true}'
                ),
                _exchange("PUT", merge_url, 200, '{"iid": 5}', request_body=good_body),
                # Omitted expected_head falls back to reading current.head_sha.
                _exchange("GET", mr_url, 200, mr_payload),
                _exchange(
                    "GET", proj_url, 200, '{"remove_source_branch_after_merge": true}'
                ),
                _exchange(
                    "PUT", merge_url, 200, '{"iid": 5}', request_body=fallback_body
                ),
            ]
        )
    )
    pulls = GitlabForge(_GL, token="t", opener=opener).repository("acme", "ws").pr
    with pytest.raises(ForgeError, match="SHA does not match") as mismatch:
        pulls.merge_now(5, title="feat: pin", expected_head="stale111")
    assert mismatch.value.status == 409
    pulls.merge_now(5, title="feat: pin", expected_head="good222")
    pulls.merge_now(5, title="feat: pin")
    opener.verify_exhausted()


def test_gitlab_merge_now_and_arm_send_merge_commit_message_when_body_present() -> None:
    proj_url = f"{_GL}/projects/acme%2Fws"
    mr_url = f"{_GL}/projects/acme%2Fws/merge_requests/5"
    merge_url = f"{mr_url}/merge"
    body_text = "Batch member body.\n\n[skip ci] (1/2 in batch abcdef123456; PR #5)"
    full_message = f"feat: batch member\n\n{body_text}"
    merge_now_body = json.dumps(
        {
            "sha": "good222",
            "squash": True,
            "squash_commit_message": full_message,
            "should_remove_source_branch": True,
            "merge_commit_message": full_message,
        }
    )
    arm_body = json.dumps(
        {
            "sha": "fetched333",
            "merge_when_pipeline_succeeds": True,
            "squash": True,
            "squash_commit_message": full_message,
            "should_remove_source_branch": True,
            "merge_commit_message": full_message,
        }
    )
    mr_payload = json.dumps(
        {
            "iid": 5,
            "title": "feat: batch member",
            "description": "",
            "state": "opened",
            "source_branch": "feat/batch",
            "target_branch": "main",
            "sha": "fetched333",
            "web_url": "http://gl.invalid/acme/ws/-/merge_requests/5",
        }
    )
    opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "GET", proj_url, 200, '{"remove_source_branch_after_merge": true}'
                ),
                _exchange(
                    "PUT", merge_url, 200, '{"iid": 5}', request_body=merge_now_body
                ),
                _exchange("GET", mr_url, 200, mr_payload),
                _exchange(
                    "GET", proj_url, 200, '{"remove_source_branch_after_merge": true}'
                ),
                _exchange("PUT", merge_url, 200, '{"iid": 5}', request_body=arm_body),
            ]
        )
    )
    pulls = GitlabForge(_GL, token="t", opener=opener).repository("acme", "ws").pr
    pulls.merge_now(
        5, title="feat: batch member", message=body_text, expected_head="good222"
    )
    pulls.arm(5, title="feat: batch member", message=body_text)
    opener.verify_exhausted()


def test_gitea_merge_now_pins_expected_head_and_refuses_mismatch() -> None:
    url = f"{_GT}/repos/acme/ws/pulls/5/merge"
    stale_body = json.dumps(
        {
            "Do": "squash",
            "merge_title_field": "feat: pin",
            "merge_message_field": "",
            "head_commit_id": "stale111",
        }
    )
    good_body = json.dumps(
        {
            "Do": "squash",
            "merge_title_field": "feat: pin",
            "merge_message_field": "",
            "head_commit_id": "good222",
        }
    )
    unpinned_body = json.dumps(
        {
            "Do": "squash",
            "merge_title_field": "feat: pin",
            "merge_message_field": "",
        }
    )
    opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "POST",
                    url,
                    409,
                    '{"message": "head commit id does not match"}',
                    request_body=stale_body,
                ),
                _exchange("POST", url, 200, "", request_body=good_body),
                _exchange("POST", url, 200, "", request_body=unpinned_body),
            ]
        )
    )
    pulls = GiteaForge(_GT, token="t", opener=opener).repository("acme", "ws").pr
    # Mismatch refusal FIRST.
    with pytest.raises(ForgeError, match="head commit id") as mismatch:
        pulls.merge_now(5, title="feat: pin", expected_head="stale111")
    assert mismatch.value.status == 409
    # Matching expected_head sends "head_commit_id" and succeeds.
    pulls.merge_now(5, title="feat: pin", expected_head="good222")
    # Omitted expected_head omits "head_commit_id".
    pulls.merge_now(5, title="feat: pin")
    opener.verify_exhausted()


# --- label_applied_at (fallbacks and refusals tested FIRST) ----------------


def test_github_label_applied_at_fallback_and_newest_event() -> None:
    events_url = f"{_GH}/repos/acme/ws/issues/5/events?page=1&per_page=100"
    opener = ReplayOpener(
        Cassette(
            [
                # Fallbacks FIRST: 404 and server error both return "".
                _exchange("GET", events_url, 404, '{"message": "Not Found"}'),
                _exchange("GET", events_url, 500, '{"message": "Server Error"}'),
                # No matching label event returns "".
                _exchange(
                    "GET",
                    events_url,
                    200,
                    json.dumps(
                        [
                            {
                                "event": "labeled",
                                "label": {"name": "other"},
                                "created_at": "2026-01-01T00:01:00Z",
                            },
                            {
                                "event": "unlabeled",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:02:00Z",
                            },
                        ]
                    ),
                ),
                # Multiple labeled events for the label: newest wins.
                _exchange(
                    "GET",
                    events_url,
                    200,
                    json.dumps(
                        [
                            {
                                "event": "labeled",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:01:00Z",
                            },
                            {
                                "event": "unlabeled",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:02:00Z",
                            },
                            {
                                "event": "labeled",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:05:00Z",
                            },
                            {
                                "event": "labeled",
                                "label": {"name": "ci:urgent"},
                                "created_at": "2026-01-01T00:09:00Z",
                            },
                        ]
                    ),
                ),
            ]
        )
    )
    pulls = GithubForge(_GH, token="t", opener=opener).repository("acme", "ws").pr
    assert pulls.label_applied_at(5, "ci:queued") == ""
    assert pulls.label_applied_at(5, "ci:queued") == ""
    assert pulls.label_applied_at(5, "ci:queued") == ""
    assert pulls.label_applied_at(5, "ci:queued") == "2026-01-01T00:05:00Z"
    opener.verify_exhausted()


def test_gitlab_label_applied_at_fallback_and_newest_event() -> None:
    events_url = (
        f"{_GL}/projects/acme%2Fws/merge_requests/5"
        "/resource_label_events?page=1&per_page=100"
    )
    opener = ReplayOpener(
        Cassette(
            [
                # Fallbacks FIRST: 404 and server error return "".
                _exchange("GET", events_url, 404, '{"message": "404 Not found"}'),
                _exchange("GET", events_url, 503, '{"message": "Unavailable"}'),
                # Deleted label (label: null) and remove actions are ignored.
                _exchange(
                    "GET",
                    events_url,
                    200,
                    json.dumps(
                        [
                            {
                                "action": "add",
                                "label": None,
                                "created_at": "2026-01-01T00:01:00Z",
                            },
                            {
                                "action": "remove",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:02:00Z",
                            },
                        ]
                    ),
                ),
                # Multiple add events: newest wins even when out of order.
                _exchange(
                    "GET",
                    events_url,
                    200,
                    json.dumps(
                        [
                            {
                                "action": "add",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:05:00.000Z",
                            },
                            {
                                "action": "add",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:01:00.000Z",
                            },
                            {
                                "action": "add",
                                "label": {"name": "ci:urgent"},
                                "created_at": "2026-01-01T00:09:00.000Z",
                            },
                        ]
                    ),
                ),
            ]
        )
    )
    pulls = GitlabForge(_GL, token="t", opener=opener).repository("acme", "ws").pr
    assert pulls.label_applied_at(5, "ci:queued") == ""
    assert pulls.label_applied_at(5, "ci:queued") == ""
    assert pulls.label_applied_at(5, "ci:queued") == ""
    assert pulls.label_applied_at(5, "ci:queued") == "2026-01-01T00:05:00.000Z"
    opener.verify_exhausted()


def test_gitea_label_applied_at_fallback_and_newest_event() -> None:
    timeline_url = f"{_GT}/repos/acme/ws/issues/5/timeline?page=1&limit=50"
    opener = ReplayOpener(
        Cassette(
            [
                # Fallbacks FIRST: 404 and server error return "".
                _exchange("GET", timeline_url, 404, '{"message": "Not Found"}'),
                _exchange("GET", timeline_url, 500, '{"message": "Internal Error"}'),
                # Removal event (body == "") and other event types return "".
                _exchange(
                    "GET",
                    timeline_url,
                    200,
                    json.dumps(
                        [
                            {
                                "type": "comment",
                                "body": "hi",
                                "created_at": "2026-01-01T00:01:00Z",
                            },
                            {
                                "type": "label",
                                "body": "",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:02:00Z",
                            },
                        ]
                    ),
                ),
                # Multiple label add events: newest non-epoch timestamp wins.
                _exchange(
                    "GET",
                    timeline_url,
                    200,
                    json.dumps(
                        [
                            {
                                "type": "label",
                                "body": "1",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:01:00Z",
                            },
                            {
                                "type": "label",
                                "body": "",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:02:00Z",
                            },
                            {
                                "type": "label",
                                "body": "1",
                                "label": {"name": "ci:queued"},
                                "created_at": "2026-01-01T00:06:00Z",
                            },
                            {
                                "type": "label",
                                "body": "1",
                                "label": {"name": "ci:urgent"},
                                "created_at": "2026-01-01T00:08:00Z",
                            },
                        ]
                    ),
                ),
            ]
        )
    )
    pulls = GiteaForge(_GT, token="t", opener=opener).repository("acme", "ws").pr
    assert pulls.label_applied_at(5, "ci:queued") == ""
    assert pulls.label_applied_at(5, "ci:queued") == ""
    assert pulls.label_applied_at(5, "ci:queued") == ""
    assert pulls.label_applied_at(5, "ci:queued") == "2026-01-01T00:06:00Z"
    opener.verify_exhausted()


def test_fake_label_applied_at_tracks_add_remove_and_override() -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws")
    repo.configure(
        RepoConfig(
            labels=(
                Label(name="ci:queued", color="0e8a16"),
                Label(name="ci:urgent", color="d93f0b"),
            )
        )
    )
    fake.push("acme", "ws", "feat/a")
    pr1 = repo.pr.open("feat/a", "main", "feat: a", "")
    fake.push("acme", "ws", "feat/b")
    pr2 = repo.pr.open("feat/b", "main", "feat: b", "")

    # Fallback FIRST: missing PR and unlabelled PR both return "".
    assert repo.pr.label_applied_at(999, "ci:queued") == ""
    assert repo.pr.label_applied_at(pr1.number, "ci:queued") == ""
    assert pr1.created_at and pr2.created_at and pr1.created_at < pr2.created_at

    # Labelling PR #2 before PR #1 records an earlier timestamp for PR #2.
    repo.pr.add_labels(pr2.number, ("ci:queued",))
    t2 = repo.pr.label_applied_at(pr2.number, "ci:queued")
    repo.pr.add_labels(pr1.number, ("ci:queued",))
    t1 = repo.pr.label_applied_at(pr1.number, "ci:queued")
    assert t2 and t1 and t2 < t1

    # Idempotent re-add keeps the original timestamp.
    repo.pr.add_labels(pr2.number, ("ci:queued",))
    assert repo.pr.label_applied_at(pr2.number, "ci:queued") == t2

    # Removing clears timestamp; re-adding records a newer timestamp.
    repo.pr.remove_label(pr2.number, "ci:queued")
    assert repo.pr.label_applied_at(pr2.number, "ci:queued") == ""
    repo.pr.add_labels(pr2.number, ("ci:queued",))
    t2_readded = repo.pr.label_applied_at(pr2.number, "ci:queued")
    assert t2_readded > t1

    # Explicit test helper overrides or clears timestamp cleanly.
    fake.set_label_applied_at("acme", "ws", pr1.number, "ci:queued", "")
    assert repo.pr.label_applied_at(pr1.number, "ci:queued") == ""
    fake.set_label_applied_at(
        "acme", "ws", pr1.number, "ci:queued", "2026-01-01T00:00:05Z"
    )
    assert repo.pr.label_applied_at(pr1.number, "ci:queued") == "2026-01-01T00:00:05Z"


# --- is_behind (fallbacks and closed/missing PRs tested FIRST) -------------


def test_github_is_behind_fallbacks_and_compare() -> None:
    pr_url = f"{_GH}/repos/acme/ws/pulls/5"
    compare_url = f"{_GH}/repos/acme/ws/compare/main...head123"
    open_pr = json.dumps(
        {
            "number": 5,
            "title": "feat: x",
            "body": "",
            "state": "open",
            "merged": False,
            "head": {"ref": "feat/x", "sha": "head123"},
            "base": {"ref": "main"},
        }
    )
    closed_pr = json.dumps(
        {
            "number": 5,
            "title": "feat: x",
            "body": "",
            "state": "closed",
            "merged": True,
            "head": {"ref": "feat/x", "sha": "head123"},
            "base": {"ref": "main"},
        }
    )
    opener = ReplayOpener(
        Cassette(
            [
                # Missing and closed PRs return False without comparing.
                _exchange("GET", pr_url, 404, '{"message": "Not Found"}'),
                _exchange("GET", pr_url, 200, closed_pr),
                # Compare 404 and 422 return False.
                _exchange("GET", pr_url, 200, open_pr),
                _exchange("GET", compare_url, 404, '{"message": "Not Found"}'),
                _exchange("GET", pr_url, 200, open_pr),
                _exchange("GET", compare_url, 422, '{"message": "Unprocessable"}'),
                # Up-to-date (behind_by == 0) returns False.
                _exchange("GET", pr_url, 200, open_pr),
                _exchange("GET", compare_url, 200, '{"behind_by": 0, "ahead_by": 2}'),
                # Behind (behind_by > 0) returns True.
                _exchange("GET", pr_url, 200, open_pr),
                _exchange("GET", compare_url, 200, '{"behind_by": 3, "ahead_by": 1}'),
            ]
        )
    )
    pulls = GithubForge(_GH, token="t", opener=opener).repository("acme", "ws").pr
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is True
    opener.verify_exhausted()


def test_gitlab_is_behind_fallbacks_and_compare() -> None:
    mr_url = f"{_GL}/projects/acme%2Fws/merge_requests/5"
    compare_url = f"{_GL}/projects/acme%2Fws/repository/compare?from=head123&to=main"
    open_mr = json.dumps(
        {
            "iid": 5,
            "title": "feat: x",
            "description": "",
            "state": "opened",
            "source_branch": "feat/x",
            "target_branch": "main",
            "sha": "head123",
        }
    )
    merged_mr = json.dumps(
        {
            "iid": 5,
            "title": "feat: x",
            "description": "",
            "state": "merged",
            "source_branch": "feat/x",
            "target_branch": "main",
            "sha": "head123",
        }
    )
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", mr_url, 404, '{"message": "404 Not found"}'),
                _exchange("GET", mr_url, 200, merged_mr),
                _exchange("GET", mr_url, 200, open_mr),
                _exchange("GET", compare_url, 404, '{"message": "404 Ref Not Found"}'),
                _exchange("GET", mr_url, 200, open_mr),
                _exchange("GET", compare_url, 200, '{"commits": []}'),
                _exchange("GET", mr_url, 200, open_mr),
                _exchange("GET", compare_url, 200, '{"commits": [{"id": "abc"}]}'),
            ]
        )
    )
    pulls = GitlabForge(_GL, token="t", opener=opener).repository("acme", "ws").pr
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is True
    opener.verify_exhausted()


def test_gitea_is_behind_fallbacks_and_compare() -> None:
    pr_url = f"{_GT}/repos/acme/ws/pulls/5"
    compare_url = f"{_GT}/repos/acme/ws/compare/head123...main"
    open_pr = json.dumps(
        {
            "number": 5,
            "title": "feat: x",
            "body": "",
            "state": "open",
            "merged": False,
            "head": {"ref": "feat/x", "sha": "head123"},
            "base": {"ref": "main"},
        }
    )
    closed_pr = json.dumps(
        {
            "number": 5,
            "title": "feat: x",
            "body": "",
            "state": "closed",
            "merged": False,
            "head": {"ref": "feat/x", "sha": "head123"},
            "base": {"ref": "main"},
        }
    )
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", pr_url, 404, '{"message": "Not Found"}'),
                _exchange("GET", pr_url, 200, closed_pr),
                _exchange("GET", pr_url, 200, open_pr),
                _exchange("GET", compare_url, 404, '{"message": "Not Found"}'),
                _exchange("GET", pr_url, 200, open_pr),
                _exchange(
                    "GET", compare_url, 200, '{"total_commits": 0, "commits": []}'
                ),
                _exchange("GET", pr_url, 200, open_pr),
                _exchange(
                    "GET", compare_url, 200, '{"total_commits": 2, "commits": [{}, {}]}'
                ),
                # Fallback to len(commits) when total_commits is absent.
                _exchange("GET", pr_url, 200, open_pr),
                _exchange("GET", compare_url, 200, '{"commits": [{"sha": "c1"}]}'),
            ]
        )
    )
    pulls = GiteaForge(_GT, token="t", opener=opener).repository("acme", "ws").pr
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is False
    assert pulls.is_behind(5) is True
    assert pulls.is_behind(5) is True
    opener.verify_exhausted()


def test_fake_is_behind_tracks_base_advance_update_and_close() -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws")
    sha = fake.push("acme", "ws", "feat/a")
    fake.settle("acme", "ws", sha)
    pr = repo.pr.open("feat/a", "main", "feat: a", "")

    assert repo.pr.is_behind(999) is False
    assert repo.pr.is_behind(pr.number) is False

    # Base advances -> behind; even if merge_hold is overridden to "clean".
    fake.push("acme", "ws", "main")
    fake.set_merge_hold("acme", "ws", pr.number, "clean")
    assert repo.pr.is_behind(pr.number) is True

    # update_branch brings PR up to date.
    repo.pr.update_branch(pr.number)
    assert repo.pr.is_behind(pr.number) is False

    # Closed PR reads False even after base advances again.
    fake.push("acme", "ws", "main")
    assert repo.pr.is_behind(pr.number) is True
    repo.pr.close(pr.number)
    assert repo.pr.is_behind(pr.number) is False


# --- RepoConfig.block_on_outdated across forges ----------------------------


def test_configure_block_on_outdated_across_github_gitea_gitlab_and_fake() -> None:
    # GitHub: block_on_outdated=True writes strict=True and preserves existing contexts.
    repo_url = f"{_GH}/repos/acme/ws"
    prot_url = f"{_GH}/repos/acme/ws/branches/main/protection"
    repo_json = json.dumps({"default_branch": "main", "private": True})
    existing_prot = json.dumps(
        {
            "required_status_checks": {"strict": False, "contexts": ["gate"]},
            "required_pull_request_reviews": None,
        }
    )
    expected_gh_put = json.dumps(
        {
            "required_status_checks": {"strict": True, "contexts": ["gate"]},
            "enforce_admins": True,
            "required_pull_request_reviews": None,
            "restrictions": None,
        }
    )
    gh_opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", repo_url, 200, repo_json),
                _exchange("GET", prot_url, 200, existing_prot),
                _exchange("PUT", prot_url, 200, "{}", request_body=expected_gh_put),
            ]
        )
    )
    GithubForge(_GH, token="t", opener=gh_opener).repository("acme", "ws").configure(
        RepoConfig(block_on_outdated=True)
    )
    gh_opener.verify_exhausted()

    # Gitea: block_on_outdated=True writes block_on_outdated_branch=True on PATCH/POST.
    gt_repo_url = f"{_GT}/repos/acme/ws"
    gt_prot_url = f"{_GT}/repos/acme/ws/branch_protections/main"
    expected_gt_patch = json.dumps(
        {
            "branch_name": "main",
            "rule_name": "main",
            "apply_to_admins": True,
            "block_on_outdated_branch": True,
        }
    )
    gt_opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", gt_repo_url, 200, repo_json),
                _exchange("GET", gt_prot_url, 200, '{"branch_name": "main"}'),
                _exchange(
                    "PATCH", gt_prot_url, 200, "{}", request_body=expected_gt_patch
                ),
            ]
        )
    )
    GiteaForge(_GT, token="t", opener=gt_opener).repository("acme", "ws").configure(
        RepoConfig(block_on_outdated=True)
    )
    gt_opener.verify_exhausted()

    # GitLab: block_on_outdated is ignored cleanly without network traffic or error.
    gl_opener = ReplayOpener(Cassette([]))
    GitlabForge(_GL, token="t", opener=gl_opener).repository("acme", "ws").configure(
        RepoConfig(block_on_outdated=True)
    )
    gl_opener.verify_exhausted()

    # FakeForge: block_on_outdated sets protection and survives subsequent configures.
    fake = FakeForge()
    fake_repo = fake.create_repo("acme", "ws")
    fake_repo.configure(RepoConfig(block_on_outdated=True))
    prot = fake_repo.protection("main")
    assert prot is not None and prot.block_on_outdated is True
    fake_repo.configure(RepoConfig(required_contexts=("gate",)))
    prot_after = fake_repo.protection("main")
    assert prot_after is not None
    assert prot_after.block_on_outdated is True
    assert prot_after.required_contexts == ("gate",)


# --- Repository.branch_sha, PullRequest.is_fork, PullRequests.head_ref -----


def test_branch_sha_is_fork_and_head_ref_conformance() -> None:
    """Conformance for branch_sha, is_fork, and head_ref across all forges."""
    # --- GitHub (fallbacks / fork / deleted-fork tested FIRST) ---
    gh_missing = f"{_GH}/repos/acme/ws/branches/does-not-exist"
    gh_main = f"{_GH}/repos/acme/ws/branches/main"
    gh_pr_deleted_fork = f"{_GH}/repos/acme/ws/pulls/1"
    gh_pr_fork = f"{_GH}/repos/acme/ws/pulls/2"
    gh_pr_same = f"{_GH}/repos/acme/ws/pulls/3"
    gh_opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", gh_missing, 404, '{"message": "Branch not found"}'),
                _exchange(
                    "GET",
                    gh_main,
                    200,
                    json.dumps({"name": "main", "commit": {"sha": "a" * 40}}),
                ),
                # Deleted fork repo (head.repo is null): must be treated as fork!
                _exchange(
                    "GET",
                    gh_pr_deleted_fork,
                    200,
                    json.dumps(
                        {
                            "number": 1,
                            "title": "feat: deleted fork",
                            "body": "",
                            "state": "open",
                            "merged": False,
                            "head": {
                                "ref": "patch-1",
                                "sha": "1" * 40,
                                "label": "stranger:patch-1",
                                "repo": None,
                            },
                            "base": {
                                "ref": "main",
                                "sha": "a" * 40,
                                "label": "acme:main",
                                "repo": {"id": 100, "full_name": "acme/ws"},
                            },
                        }
                    ),
                ),
                # Active fork PR (head.repo.id != base.repo.id).
                _exchange(
                    "GET",
                    gh_pr_fork,
                    200,
                    json.dumps(
                        {
                            "number": 2,
                            "title": "feat: fork",
                            "body": "",
                            "state": "open",
                            "merged": False,
                            "head": {
                                "ref": "feat/fork",
                                "sha": "2" * 40,
                                "label": "contrib:feat/fork",
                                "repo": {"id": 200, "full_name": "contrib/ws"},
                            },
                            "base": {
                                "ref": "main",
                                "sha": "a" * 40,
                                "label": "acme:main",
                                "repo": {"id": 100, "full_name": "acme/ws"},
                            },
                        }
                    ),
                ),
                # Same-repo PR (head.repo.id == base.repo.id).
                _exchange(
                    "GET",
                    gh_pr_same,
                    200,
                    json.dumps(
                        {
                            "number": 3,
                            "title": "feat: same",
                            "body": "",
                            "state": "open",
                            "merged": False,
                            "head": {
                                "ref": "feat/same",
                                "sha": "3" * 40,
                                "label": "acme:feat/same",
                                "repo": {"id": 100, "full_name": "acme/ws"},
                            },
                            "base": {
                                "ref": "main",
                                "sha": "a" * 40,
                                "label": "acme:main",
                                "repo": {"id": 100, "full_name": "acme/ws"},
                            },
                        }
                    ),
                ),
            ]
        )
    )
    gh_repo = GithubForge(_GH, token="t", opener=gh_opener).repository("acme", "ws")
    assert gh_repo.branch_sha("does-not-exist") is None
    assert gh_repo.branch_sha("main") == "a" * 40
    assert gh_repo.pr.head_ref(42) == "refs/pull/42/head"
    pr_del = gh_repo.pr.get(1)
    pr_fk = gh_repo.pr.get(2)
    pr_sm = gh_repo.pr.get(3)
    assert pr_del is not None and pr_del.is_fork is True
    assert pr_fk is not None and pr_fk.is_fork is True
    assert pr_sm is not None and pr_sm.is_fork is False
    gh_opener.verify_exhausted()

    # --- GitLab (missing branch, deleted fork, fork MR, same-repo MR) ---
    gl_missing = f"{_GL}/projects/acme%2Fws/repository/branches/does-not-exist"
    gl_main = f"{_GL}/projects/acme%2Fws/repository/branches/main"
    gl_mr_deleted_fork = f"{_GL}/projects/acme%2Fws/merge_requests/1"
    gl_mr_fork = f"{_GL}/projects/acme%2Fws/merge_requests/2"
    gl_mr_same = f"{_GL}/projects/acme%2Fws/merge_requests/3"
    gl_opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "GET", gl_missing, 404, '{"message": "404 Branch Not Found"}'
                ),
                _exchange(
                    "GET",
                    gl_main,
                    200,
                    json.dumps({"name": "main", "commit": {"id": "b" * 40}}),
                ),
                _exchange(
                    "GET",
                    gl_mr_deleted_fork,
                    200,
                    json.dumps(
                        {
                            "iid": 1,
                            "title": "feat: deleted fork",
                            "description": "",
                            "state": "opened",
                            "source_branch": "patch-1",
                            "target_branch": "main",
                            "sha": "1" * 40,
                            "source_project_id": None,
                            "target_project_id": 818,
                        }
                    ),
                ),
                _exchange(
                    "GET",
                    gl_mr_fork,
                    200,
                    json.dumps(
                        {
                            "iid": 2,
                            "title": "feat: fork",
                            "description": "",
                            "state": "opened",
                            "source_branch": "feat/fork",
                            "target_branch": "main",
                            "sha": "2" * 40,
                            "source_project_id": 999,
                            "target_project_id": 818,
                        }
                    ),
                ),
                _exchange(
                    "GET",
                    gl_mr_same,
                    200,
                    json.dumps(
                        {
                            "iid": 3,
                            "title": "feat: same",
                            "description": "",
                            "state": "opened",
                            "source_branch": "feat/same",
                            "target_branch": "main",
                            "sha": "3" * 40,
                            "source_project_id": 818,
                            "target_project_id": 818,
                        }
                    ),
                ),
            ]
        )
    )
    gl_repo = GitlabForge(_GL, token="t", opener=gl_opener).repository("acme", "ws")
    assert gl_repo.branch_sha("does-not-exist") is None
    assert gl_repo.branch_sha("main") == "b" * 40
    assert gl_repo.pr.head_ref(42) == "refs/merge-requests/42/head"
    mr_del = gl_repo.pr.get(1)
    mr_fk = gl_repo.pr.get(2)
    mr_sm = gl_repo.pr.get(3)
    assert mr_del is not None and mr_del.is_fork is True
    assert mr_fk is not None and mr_fk.is_fork is True
    assert mr_sm is not None and mr_sm.is_fork is False
    gl_opener.verify_exhausted()

    # --- Gitea (missing branch, deleted fork, fork PR, same-repo PR) ---
    gt_missing = f"{_GT}/repos/acme/ws/branches/does-not-exist"
    gt_main = f"{_GT}/repos/acme/ws/branches/main"
    gt_pr_deleted_fork = f"{_GT}/repos/acme/ws/pulls/1"
    gt_pr_fork = f"{_GT}/repos/acme/ws/pulls/2"
    gt_pr_same = f"{_GT}/repos/acme/ws/pulls/3"
    gt_opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", gt_missing, 404, '{"message": "not found"}'),
                _exchange(
                    "GET",
                    gt_main,
                    200,
                    json.dumps({"name": "main", "commit": {"id": "c" * 40}}),
                ),
                _exchange(
                    "GET",
                    gt_pr_deleted_fork,
                    200,
                    json.dumps(
                        {
                            "number": 1,
                            "title": "feat: deleted fork",
                            "body": "",
                            "state": "open",
                            "merged": False,
                            "head": {
                                "ref": "patch-1",
                                "sha": "1" * 40,
                                "label": "stranger:patch-1",
                                "repo_id": 0,
                                "repo": None,
                            },
                            "base": {
                                "ref": "main",
                                "sha": "c" * 40,
                                "label": "main",
                                "repo_id": 198,
                                "repo": {"id": 198, "full_name": "acme/ws"},
                            },
                        }
                    ),
                ),
                _exchange(
                    "GET",
                    gt_pr_fork,
                    200,
                    json.dumps(
                        {
                            "number": 2,
                            "title": "feat: fork",
                            "body": "",
                            "state": "open",
                            "merged": False,
                            "head": {
                                "ref": "feat/fork",
                                "sha": "2" * 40,
                                "label": "contrib:feat/fork",
                                "repo_id": 250,
                                "repo": {"id": 250, "full_name": "contrib/ws"},
                            },
                            "base": {
                                "ref": "main",
                                "sha": "c" * 40,
                                "label": "main",
                                "repo_id": 198,
                                "repo": {"id": 198, "full_name": "acme/ws"},
                            },
                        }
                    ),
                ),
                _exchange(
                    "GET",
                    gt_pr_same,
                    200,
                    json.dumps(
                        {
                            "number": 3,
                            "title": "feat: same",
                            "body": "",
                            "state": "open",
                            "merged": False,
                            "head": {
                                "ref": "feat/same",
                                "sha": "3" * 40,
                                "label": "feat/same",
                                "repo_id": 198,
                                "repo": {"id": 198, "full_name": "acme/ws"},
                            },
                            "base": {
                                "ref": "main",
                                "sha": "c" * 40,
                                "label": "main",
                                "repo_id": 198,
                                "repo": {"id": 198, "full_name": "acme/ws"},
                            },
                        }
                    ),
                ),
            ]
        )
    )
    gt_repo = GiteaForge(_GT, token="t", opener=gt_opener).repository("acme", "ws")
    assert gt_repo.branch_sha("does-not-exist") is None
    assert gt_repo.branch_sha("main") == "c" * 40
    assert gt_repo.pr.head_ref(42) == "refs/pull/42/head"
    gt_del = gt_repo.pr.get(1)
    gt_fk = gt_repo.pr.get(2)
    gt_sm = gt_repo.pr.get(3)
    assert gt_del is not None and gt_del.is_fork is True
    assert gt_fk is not None and gt_fk.is_fork is True
    assert gt_sm is not None and gt_sm.is_fork is False
    gt_opener.verify_exhausted()

    # --- FakeForge parity ---
    fake = FakeForge()
    upstream = fake.create_repo("acme", "ws")
    assert upstream.branch_sha("does-not-exist") is None
    main_sha = fake.push("acme", "ws", "main")
    assert upstream.branch_sha("main") == main_sha
    assert upstream.pr.head_ref(42) == "refs/pull/42/head"

    fake.push("acme", "ws", "feat/same")
    same_pr = upstream.pr.open("feat/same", "main", "feat: same", "")
    assert same_pr.is_fork is False

    fake.fork_repo("acme", "ws", into="contrib")
    fake.push("contrib", "ws", "feat/fork")
    fork_pr = upstream.pr.open(
        "feat/fork", "main", "feat: fork", "", head_repo="contrib"
    )
    assert fork_pr.is_fork is True
    fetched_fork = upstream.pr.get(fork_pr.number)
    assert fetched_fork is not None and fetched_fork.is_fork is True


def test_gitlab_download_asset_rewrites_project_upload_web_url_to_api_route() -> None:
    """GitLab 18.x private upload web URLs rewrite to the authenticated API route."""
    base = f"{_GL}/projects/acme%2Fws"
    tag = "packages/forge/v0.0.2"
    enc_tag = "packages%2Fforge%2Fv0.0.2"
    web_url = "http://gl.invalid/-/project/46/uploads/4fdd2813/notes.txt"
    api_url = f"{_GL}/projects/46/uploads/4fdd2813/notes.txt"
    opener = ReplayOpener(
        Cassette(
            [
                _exchange(
                    "GET",
                    f"{base}/releases/{enc_tag}",
                    200,
                    '{"tag_name": "packages/forge/v0.0.2"}',
                ),
                _exchange(
                    "GET",
                    f"{base}/releases/{enc_tag}/assets/links",
                    200,
                    json.dumps([{"name": "notes.txt", "url": web_url}]),
                ),
                _exchange("GET", api_url, 200, "the notes"),
            ]
        )
    )
    repo = GitlabForge(_GL, token="t", opener=opener).repository("acme", "ws")
    assert repo.release.download_asset(tag, "notes.txt") == b"the notes"
    opener.verify_exhausted()
