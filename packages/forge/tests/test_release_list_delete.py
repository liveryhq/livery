"""Unit tests for ``Releases.list`` and ``Releases.delete`` across all backends."""

from __future__ import annotations

import json

from livery.forge import GiteaForge, GithubForge, GitlabForge
from livery.forge.testing import Cassette, Exchange, FakeForge, ReplayOpener

_GH = "https://api.github.com"
_GL = "http://gl.invalid/api/v4"
_GT = "http://g.invalid/api/v1"


def _exchange(method: str, url: str, status: int, body: str) -> Exchange:
    return Exchange(
        method=method,
        url=url,
        request_body="",
        status=status,
        reason="",
        content_type="application/json",
        response_body=body,
    )


def test_github_releases_list_and_delete() -> None:
    list_url = f"{_GH}/repos/acme/ws/releases?per_page=100&page=1"
    tag_url = f"{_GH}/repos/acme/ws/releases/tags/packages%2Fcore%2Fv0.1.0"
    missing_url = f"{_GH}/repos/acme/ws/releases/tags/packages%2Fcore%2Fv9.9.9"
    delete_url = f"{_GH}/repos/acme/ws/releases/42"
    release_json = {
        "id": 42,
        "tag_name": "packages/core/v0.1.0",
        "name": "core v0.1.0",
        "body": "notes",
        "prerelease": False,
        "html_url": "https://github.com/acme/ws/releases/tag/packages/core/v0.1.0",
    }
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", list_url, 200, json.dumps([release_json])),
                _exchange("GET", tag_url, 200, json.dumps(release_json)),
                _exchange("DELETE", delete_url, 204, ""),
                _exchange("GET", missing_url, 404, '{"message": "Not Found"}'),
                _exchange("GET", tag_url, 200, json.dumps(release_json)),
                _exchange("DELETE", delete_url, 404, '{"message": "Not Found"}'),
            ]
        )
    )
    releases = (
        GithubForge(_GH, token="t", opener=opener).repository("acme", "ws").release
    )
    listed = releases.list()
    assert len(listed) == 1
    assert listed[0].tag == "packages/core/v0.1.0"
    assert listed[0].id == 42
    assert releases.delete("packages/core/v0.1.0") is True
    assert releases.delete("packages/core/v9.9.9") is False
    # Racing 404 on DELETE after GET also reports False idempotently.
    assert releases.delete("packages/core/v0.1.0") is False
    opener.verify_exhausted()


def test_gitea_releases_list_and_delete() -> None:
    list_url = f"{_GT}/repos/acme/ws/releases?limit=50&page=1"
    tag_url = f"{_GT}/repos/acme/ws/releases/tags/packages%2Fcore%2Fv0.1.0"
    missing_url = f"{_GT}/repos/acme/ws/releases/tags/packages%2Fcore%2Fv9.9.9"
    delete_url = f"{_GT}/repos/acme/ws/releases/7"
    release_json = {
        "id": 7,
        "tag_name": "packages/core/v0.1.0",
        "name": "core v0.1.0",
        "body": "notes",
        "prerelease": False,
        "html_url": "http://g.invalid/acme/ws/releases/tag/packages/core/v0.1.0",
    }
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", list_url, 200, json.dumps([release_json])),
                _exchange("GET", tag_url, 200, json.dumps(release_json)),
                _exchange("DELETE", delete_url, 204, ""),
                _exchange("GET", missing_url, 404, '{"message": "Not Found"}'),
            ]
        )
    )
    releases = (
        GiteaForge(_GT, token="t", opener=opener).repository("acme", "ws").release
    )
    listed = releases.list()
    assert len(listed) == 1
    assert listed[0].tag == "packages/core/v0.1.0"
    assert listed[0].id == 7
    assert releases.delete("packages/core/v0.1.0") is True
    assert releases.delete("packages/core/v9.9.9") is False
    opener.verify_exhausted()


def test_gitlab_releases_list_and_delete() -> None:
    list_url = f"{_GL}/projects/acme%2Fws/releases?per_page=100&page=1"
    delete_url = f"{_GL}/projects/acme%2Fws/releases/packages%2Fcore%2Fv0.1.0"
    missing_url = f"{_GL}/projects/acme%2Fws/releases/packages%2Fcore%2Fv9.9.9"
    release_json = {
        "tag_name": "packages/core/v0.1.0",
        "name": "core v0.1.0",
        "description": "notes",
        "_links": {
            "self": "http://gl.invalid/acme/ws/-/releases/packages/core/v0.1.0",
        },
    }
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", list_url, 200, json.dumps([release_json])),
                _exchange("DELETE", delete_url, 200, json.dumps(release_json)),
                _exchange("DELETE", missing_url, 404, '{"message": "404 Not Found"}'),
            ]
        )
    )
    releases = (
        GitlabForge(_GL, token="t", opener=opener).repository("acme", "ws").release
    )
    listed = releases.list()
    assert len(listed) == 1
    assert listed[0].tag == "packages/core/v0.1.0"
    assert releases.delete("packages/core/v0.1.0") is True
    assert releases.delete("packages/core/v9.9.9") is False
    opener.verify_exhausted()


def test_fake_releases_list_and_delete_preserves_tag() -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws", private=True, description="test")
    fake.create_tag("acme", "ws", "packages/core/v0.1.0")
    fake.create_tag("acme", "ws", "packages/core/v0.2.0")
    repo.release.create("packages/core/v0.1.0", name="v0.1.0")
    repo.release.upload_asset("packages/core/v0.1.0", "a.whl", b"wheel-bytes")
    repo.release.create("packages/core/v0.2.0", name="v0.2.0")

    assert [r.tag for r in repo.release.list()] == [
        "packages/core/v0.1.0",
        "packages/core/v0.2.0",
    ]
    assert repo.release.delete("packages/core/v0.1.0") is True
    assert repo.release.delete("packages/core/v0.1.0") is False
    assert [r.tag for r in repo.release.list()] == ["packages/core/v0.2.0"]
    assert repo.release.get("packages/core/v0.1.0") is None
    # Underlying git tag remains intact so re-creating or inspecting git history works.
    repo.release.create("packages/core/v0.1.0", name="recreated")
    assert repo.release.assets("packages/core/v0.1.0") == ()
