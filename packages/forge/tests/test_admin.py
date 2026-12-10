"""Forge Admin protocol: refusals first, then cassette replay across all backends."""

from __future__ import annotations

import json

import pytest

from livery.forge import (
    Admin,
    ForgeError,
    GiteaForge,
    GithubForge,
    GitlabForge,
    PackageVersion,
    Unsupported,
)
from livery.forge.testing import Cassette, Exchange, FakeForge, ReplayOpener


def _exchange(
    method: str,
    url: str,
    status: int,
    body: object | None = None,
    *,
    request_body: str = "",
) -> Exchange:
    return Exchange(
        method=method,
        url=url,
        request_body=request_body,
        status=status,
        reason="",
        content_type="application/json" if body is not None else "",
        response_body="" if body is None else json.dumps(body),
    )


# --- Refusals and unsupported capabilities first -----------------------------


def test_fake_admin_refuses_when_capabilities_withheld() -> None:
    bare = FakeForge(capabilities=())
    admin: Admin = bare.admin
    assert not bare.supports("admin_orgs")
    assert not bare.supports("admin_users")
    assert not bare.supports("runner_tokens")
    assert not bare.supports("repo_import")
    assert not bare.supports("package_delete")

    with pytest.raises(Unsupported, match="admin_orgs"):
        admin.ensure_org("acme")
    with pytest.raises(Unsupported, match="admin_users"):
        admin.ensure_user("alice", "alice@example.invalid", "pw")
    with pytest.raises(Unsupported, match="admin_users"):
        admin.create_token("alice", "ci")
    with pytest.raises(Unsupported, match="runner_tokens"):
        admin.runner_registration_token()
    with pytest.raises(Unsupported, match="repo_import"):
        admin.import_repo("acme", "demo", "https://example.invalid/demo.git")
    with pytest.raises(Unsupported, match="package_delete"):
        admin.list_packages("acme")
    with pytest.raises(Unsupported, match="package_delete"):
        admin.delete_package_version("acme", "python", "pkg", "1.0.0")


def test_fake_admin_refuses_unknown_user_and_empty_source_url() -> None:
    fake = FakeForge()
    with pytest.raises(ForgeError) as missing_user:
        fake.admin.create_token("ghost", "ci")
    assert missing_user.value.status == 404

    with pytest.raises(ForgeError) as empty_url:
        fake.admin.import_repo("acme", "demo", "")
    assert empty_url.value.status == 422


def test_github_admin_declines_unsupported_operations_without_network() -> None:
    cassette = Cassette()
    opener = ReplayOpener(cassette)
    forge = GithubForge.connect(token="tok", opener=opener)

    assert not forge.supports("admin_orgs")
    assert not forge.supports("admin_users")
    assert not forge.supports("repo_import")
    assert not forge.supports("package_delete")
    assert forge.supports("runner_tokens")

    with pytest.raises(Unsupported, match="admin_orgs"):
        forge.admin.ensure_org("acme")
    with pytest.raises(Unsupported, match="admin_users"):
        forge.admin.ensure_user("alice", "a@example.invalid", "pw")
    with pytest.raises(Unsupported, match="admin_users"):
        forge.admin.create_token("alice", "ci")
    with pytest.raises(Unsupported, match="owner"):
        forge.admin.runner_registration_token()
    with pytest.raises(Unsupported, match="repo_import"):
        forge.admin.import_repo("acme", "demo", "https://example.invalid/demo.git")
    with pytest.raises(Unsupported, match="package_delete"):
        forge.admin.list_packages("acme")
    with pytest.raises(Unsupported, match="package_delete"):
        forge.admin.delete_package_version("acme", "python", "pkg", "1.0.0")
    opener.verify_exhausted()


def test_gitlab_admin_refuses_missing_repo_and_unsupported_package_kinds() -> None:
    cassette = Cassette()
    opener = ReplayOpener(cassette)
    forge = GitlabForge.connect(url="http://gitlab.local", token="tok", opener=opener)

    with pytest.raises(ForgeError, match="repo"):
        forge.admin.list_packages("livery")
    with pytest.raises(ForgeError, match="repo"):
        forge.admin.delete_package_version("livery", "python", "pkg", "1.0.0")
    with pytest.raises(Unsupported, match="cargo"):
        forge.admin.list_packages("livery", kind="cargo", repo="demo")
    with pytest.raises(Unsupported, match="container"):
        forge.admin.delete_package_version(
            "livery", "container", "img", "1.0.0", repo="demo"
        )
    opener.verify_exhausted()


def test_gitlab_admin_refuses_missing_user_for_token_and_failed_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("livery.forge._gitlab.time.sleep", lambda _s: None)
    base = "http://gitlab.local/api/v4"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange("GET", f"{base}/users?username=ghost", 200, []),
            _exchange("GET", f"{base}/user", 200, {"username": "root"}),
            _exchange(
                "GET",
                f"{base}/namespaces?search=livery",
                200,
                [{"id": 7, "full_path": "livery"}],
            ),
            _exchange(
                "POST",
                f"{base}/projects",
                201,
                {"path": "demo", "import_status": "started"},
                request_body=json.dumps(
                    {
                        "name": "demo",
                        "path": "demo",
                        "import_url": "https://example.invalid/demo.git",
                        "visibility": "private",
                        "description": "",
                        "namespace_id": 7,
                    }
                ),
            ),
            _exchange(
                "GET",
                f"{base}/projects/livery%2Fdemo",
                200,
                {"import_status": "failed", "import_error": "clone refused"},
            ),
        ]
    )
    opener = ReplayOpener(cassette)
    forge = GitlabForge.connect(url="http://gitlab.local", token="tok", opener=opener)

    with pytest.raises(ForgeError) as missing:
        forge.admin.create_token("ghost", "seed")
    assert missing.value.status == 404

    with pytest.raises(ForgeError, match="clone refused"):
        forge.admin.import_repo("livery", "demo", "https://example.invalid/demo.git")
    opener.verify_exhausted()


def test_gitlab_admin_refuses_import_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = iter([0.0, 121.0])
    monkeypatch.setattr("livery.forge._gitlab.time.monotonic", lambda: next(ticks))
    base = "http://gitlab.local/api/v4"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange("GET", f"{base}/user", 200, {"username": "root"}),
            _exchange(
                "POST",
                f"{base}/projects",
                201,
                {"path": "demo", "import_status": "started"},
                request_body=json.dumps(
                    {
                        "name": "demo",
                        "path": "demo",
                        "import_url": "https://example.invalid/demo.git",
                        "visibility": "private",
                        "description": "",
                    }
                ),
            ),
        ]
    )
    opener = ReplayOpener(cassette)
    forge = GitlabForge.connect(url="http://gitlab.local", token="tok", opener=opener)

    with pytest.raises(ForgeError, match="did not finish within 120s"):
        forge.admin.import_repo("root", "demo", "https://example.invalid/demo.git")
    opener.verify_exhausted()


def test_gitea_admin_propagates_delete_error() -> None:
    base = "http://gitea.local/api/v1"
    cassette = Cassette()
    cassette.exchanges.append(
        _exchange(
            "DELETE",
            f"{base}/packages/livery/pypi/loop-echo/0.1.0",
            500,
            {"message": "boom"},
        )
    )
    opener = ReplayOpener(cassette)
    forge = GiteaForge.connect(url="http://gitea.local", token="tok", opener=opener)

    with pytest.raises(ForgeError) as err:
        forge.admin.delete_package_version("livery", "python", "loop-echo", "0.1.0")
    assert err.value.status == 500
    opener.verify_exhausted()


# --- FakeForge happy paths and idempotency -----------------------------------


def test_fake_admin_lifecycle_and_packages() -> None:
    fake = FakeForge()
    fake.admin.ensure_org("livery", visibility="public")
    fake.admin.ensure_org("livery", visibility="private")
    assert fake._orgs["livery"] == "private"
    assert fake.members("livery") == ("fake-user",)

    fake.admin.ensure_user("alice", "alice@example.invalid", "pw", admin=True)
    fake.admin.ensure_user("alice", "other@example.invalid", "pw2", admin=False)
    assert fake._users["alice"]["email"] == "alice@example.invalid"

    pat = fake.admin.create_token("alice", "seed", scopes=("all",))
    assert pat.startswith("fake-pat-alice-")

    assert fake.admin.runner_registration_token().startswith("fake-runner-token-")
    assert "livery" in fake.admin.runner_registration_token(owner="livery")
    assert "livery/demo" in fake.admin.runner_registration_token(
        owner="livery", repo="demo"
    )

    imported = fake.admin.import_repo(
        "livery", "demo", "https://example.invalid/demo.git", private=False
    )
    assert imported.owner == "livery" and imported.name == "demo"

    fake.add_package("livery", "python", "livery_forge", "0.9.0")
    fake.add_package("livery", "python", "livery-workshop", "0.12.0", repo="demo")
    listed = fake.admin.list_packages("livery", kind="python", repo="demo")
    assert listed == (
        PackageVersion(kind="python", name="livery-workshop", version="0.12.0"),
        PackageVersion(kind="python", name="livery_forge", version="0.9.0"),
    )
    assert (
        fake.admin.delete_package_version(
            "livery", "python", "livery-forge", "0.9.0", repo="demo"
        )
        is True
    )
    assert (
        fake.admin.delete_package_version(
            "livery", "python", "livery-forge", "0.9.0", repo="demo"
        )
        is False
    )
    assert fake.admin.list_packages("livery", kind="python", repo="demo") == (
        PackageVersion(kind="python", name="livery-workshop", version="0.12.0"),
    )


# --- Gitea cassette tests ----------------------------------------------------


def test_gitea_admin_org_user_token_runner_and_import() -> None:
    base = "http://gitea.local/api/v1"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            # ensure_org: absent -> create
            _exchange("GET", f"{base}/orgs/livery", 404, {"message": "not found"}),
            _exchange(
                "POST",
                f"{base}/orgs",
                201,
                {"username": "livery", "visibility": "public"},
                request_body=json.dumps({"username": "livery", "visibility": "public"}),
            ),
            # ensure_org: exists with different visibility -> patch
            _exchange(
                "GET",
                f"{base}/orgs/livery",
                200,
                {"username": "livery", "visibility": "private"},
            ),
            _exchange(
                "PATCH",
                f"{base}/orgs/livery",
                200,
                {"username": "livery", "visibility": "public"},
                request_body=json.dumps({"visibility": "public"}),
            ),
            # ensure_user: absent -> create + admin patch
            _exchange("GET", f"{base}/users/alice", 404, {"message": "not found"}),
            _exchange(
                "POST",
                f"{base}/admin/users",
                201,
                {"login": "alice"},
                request_body=json.dumps(
                    {
                        "username": "alice",
                        "email": "alice@livery.local",
                        "password": "secret",
                        "must_change_password": False,
                        "visibility": "public",
                    }
                ),
            ),
            _exchange(
                "PATCH",
                f"{base}/admin/users/alice",
                200,
                {"login": "alice", "is_admin": True},
                request_body=json.dumps(
                    {"login_name": "alice", "source_id": 0, "admin": True}
                ),
            ),
            # ensure_user: already exists -> no-op
            _exchange("GET", f"{base}/users/alice", 200, {"login": "alice"}),
            # create_token
            _exchange(
                "POST",
                f"{base}/users/alice/tokens",
                201,
                {"sha1": "gitea-pat-123"},
                request_body=json.dumps({"name": "seed", "scopes": ["all"]}),
            ),
            # runner tokens: instance, org, repo (Gitea 28.0.0 uses POST)
            _exchange(
                "POST",
                f"{base}/admin/actions/runners/registration-token",
                200,
                {"token": "inst-tok"},
            ),
            _exchange(
                "POST",
                f"{base}/orgs/livery/actions/runners/registration-token",
                200,
                {"token": "org-tok"},
            ),
            _exchange(
                "POST",
                f"{base}/repos/livery/demo/actions/runners/registration-token",
                200,
                {"token": "repo-tok"},
            ),
            # import_repo
            _exchange(
                "POST",
                f"{base}/repos/migrate",
                201,
                {"name": "demo"},
                request_body=json.dumps(
                    {
                        "clone_addr": "https://example.invalid/demo.git",
                        "repo_owner": "livery",
                        "repo_name": "demo",
                        "private": True,
                        "description": "mirrored",
                        "auth_token": "up-tok",
                    }
                ),
            ),
        ]
    )
    opener = ReplayOpener(cassette)
    forge = GiteaForge.connect(url="http://gitea.local", token="tok", opener=opener)

    assert forge.supports("admin_orgs")
    assert forge.supports("admin_users")
    assert forge.supports("runner_tokens")
    assert forge.supports("repo_import")
    assert forge.supports("package_delete")

    forge.admin.ensure_org("livery", visibility="public")
    forge.admin.ensure_org("livery", visibility="public")
    forge.admin.ensure_user("alice", "alice@livery.local", "secret", admin=True)
    forge.admin.ensure_user("alice", "alice@livery.local", "secret", admin=True)
    assert forge.admin.create_token("alice", "seed") == "gitea-pat-123"
    assert forge.admin.runner_registration_token() == "inst-tok"
    assert forge.admin.runner_registration_token(owner="livery") == "org-tok"
    assert (
        forge.admin.runner_registration_token(owner="livery", repo="demo") == "repo-tok"
    )
    repo = forge.admin.import_repo(
        "livery",
        "demo",
        "https://example.invalid/demo.git",
        auth_token="up-tok",
        description="mirrored",
    )
    assert repo.owner == "livery" and repo.name == "demo"
    opener.verify_exhausted()


def test_gitea_admin_packages_pagination_and_delete() -> None:
    base = "http://gitea.local/api/v1"
    first_page = [{"name": f"pkg-{i}", "version": "0.1.0"} for i in range(50)]
    second_page = [{"name": "last-pkg", "version": "0.2.0"}]
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            # 404 on unknown owner -> empty
            _exchange(
                "GET",
                f"{base}/packages/missing?type=pypi&limit=50&page=1",
                404,
                {"message": "not found"},
            ),
            # 2-page listing
            _exchange(
                "GET",
                f"{base}/packages/livery?type=pypi&limit=50&page=1",
                200,
                first_page,
            ),
            _exchange(
                "GET",
                f"{base}/packages/livery?type=pypi&limit=50&page=2",
                200,
                second_page,
            ),
            # delete present (204) and absent (404)
            _exchange(
                "DELETE",
                f"{base}/packages/livery/pypi/last-pkg/0.2.0",
                204,
                None,
            ),
            _exchange(
                "DELETE",
                f"{base}/packages/livery/pypi/last-pkg/0.2.0",
                404,
                {"message": "not found"},
            ),
        ]
    )
    opener = ReplayOpener(cassette)
    forge = GiteaForge.connect(url="http://gitea.local", token="tok", opener=opener)

    assert forge.admin.list_packages("missing") == ()
    pkgs = forge.admin.list_packages("livery", kind="python")
    assert len(pkgs) == 51
    assert pkgs[-1] == PackageVersion(kind="python", name="last-pkg", version="0.2.0")
    assert (
        forge.admin.delete_package_version("livery", "python", "last-pkg", "0.2.0")
        is True
    )
    assert (
        forge.admin.delete_package_version("livery", "python", "last-pkg", "0.2.0")
        is False
    )
    opener.verify_exhausted()


# --- GitLab cassette tests ---------------------------------------------------


def test_gitlab_admin_group_user_token_runner_and_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("livery.forge._gitlab.time.sleep", lambda _s: None)
    base = "http://gitlab.local/api/v4"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            # ensure_org: absent -> create
            _exchange("GET", f"{base}/groups/livery", 404, {"message": "404"}),
            _exchange(
                "POST",
                f"{base}/groups",
                201,
                {"id": 7, "full_path": "livery", "visibility": "public"},
                request_body=json.dumps(
                    {"name": "livery", "path": "livery", "visibility": "public"}
                ),
            ),
            # ensure_org: exists with wrong visibility -> PUT
            _exchange(
                "GET",
                f"{base}/groups/livery",
                200,
                {"id": 7, "full_path": "livery", "visibility": "private"},
            ),
            _exchange(
                "PUT",
                f"{base}/groups/livery",
                200,
                {"id": 7, "full_path": "livery", "visibility": "public"},
                request_body=json.dumps({"visibility": "public"}),
            ),
            # ensure_user: absent -> create
            _exchange("GET", f"{base}/users?username=alice", 200, []),
            _exchange(
                "POST",
                f"{base}/users",
                201,
                {"id": 42, "username": "alice"},
                request_body=json.dumps(
                    {
                        "username": "alice",
                        "name": "alice",
                        "email": "alice@livery.local",
                        "password": "secret",
                        "skip_confirmation": True,
                        "admin": False,
                    }
                ),
            ),
            # create_token
            _exchange(
                "GET",
                f"{base}/users?username=alice",
                200,
                [{"id": 42, "username": "alice"}],
            ),
            _exchange(
                "POST",
                f"{base}/users/42/personal_access_tokens",
                201,
                {"token": "glpat-xyz"},
                request_body=json.dumps({"name": "seed", "scopes": ["api"]}),
            ),
            # runner tokens: instance, group, project
            _exchange(
                "POST",
                f"{base}/user/runners",
                201,
                {"token": "glrt-inst"},
                request_body=json.dumps(
                    {"runner_type": "instance_type", "run_untagged": True}
                ),
            ),
            _exchange("GET", f"{base}/groups/livery", 200, {"id": 7}),
            _exchange(
                "POST",
                f"{base}/user/runners",
                201,
                {"token": "glrt-group"},
                request_body=json.dumps({"runner_type": "group_type", "group_id": 7}),
            ),
            _exchange("GET", f"{base}/projects/livery%2Fdemo", 200, {"id": 99}),
            _exchange(
                "POST",
                f"{base}/user/runners",
                201,
                {"token": "glrt-proj"},
                request_body=json.dumps(
                    {"runner_type": "project_type", "project_id": 99}
                ),
            ),
            # import_repo: async poll to finished
            _exchange("GET", f"{base}/user", 200, {"username": "root"}),
            _exchange(
                "GET",
                f"{base}/namespaces?search=livery",
                200,
                [{"id": 7, "full_path": "livery"}],
            ),
            _exchange(
                "POST",
                f"{base}/projects",
                201,
                {"path": "demo", "import_status": "started"},
                request_body=json.dumps(
                    {
                        "name": "demo",
                        "path": "demo",
                        "import_url": "https://oauth2:up-tok@example.invalid/demo.git",
                        "visibility": "public",
                        "description": "mirrored",
                        "namespace_id": 7,
                    }
                ),
            ),
            _exchange(
                "GET",
                f"{base}/projects/livery%2Fdemo",
                200,
                {"import_status": "finished"},
            ),
        ]
    )
    opener = ReplayOpener(cassette)
    forge = GitlabForge.connect(url="http://gitlab.local", token="tok", opener=opener)

    assert forge.supports("admin_orgs")
    assert forge.supports("admin_users")
    assert forge.supports("runner_tokens")
    assert forge.supports("repo_import")
    assert forge.supports("package_delete")

    forge.admin.ensure_org("livery", visibility="public")
    forge.admin.ensure_org("livery", visibility="public")
    forge.admin.ensure_user("alice", "alice@livery.local", "secret")
    assert forge.admin.create_token("alice", "seed") == "glpat-xyz"
    assert forge.admin.runner_registration_token() == "glrt-inst"
    assert forge.admin.runner_registration_token(owner="livery") == "glrt-group"
    assert (
        forge.admin.runner_registration_token(owner="livery", repo="demo")
        == "glrt-proj"
    )
    repo = forge.admin.import_repo(
        "livery",
        "demo",
        "https://example.invalid/demo.git",
        auth_token="up-tok",
        private=False,
        description="mirrored",
    )
    assert repo.owner == "livery" and repo.name == "demo"
    opener.verify_exhausted()


def test_gitlab_admin_packages_list_and_delete() -> None:
    base = "http://gitlab.local/api/v4"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange(
                "GET",
                f"{base}/projects/livery%2Fdemo/packages?package_type=pypi&per_page=100&page=1",
                200,
                [{"id": 11, "name": "livery_forge", "version": "0.9.0"}],
            ),
            _exchange(
                "GET",
                f"{base}/projects/livery%2Fdemo/packages?package_type=pypi&per_page=100&page=1",
                200,
                [{"id": 11, "name": "livery_forge", "version": "0.9.0"}],
            ),
            _exchange(
                "DELETE",
                f"{base}/projects/livery%2Fdemo/packages/11",
                204,
                None,
            ),
            _exchange(
                "GET",
                f"{base}/projects/livery%2Fdemo/packages?package_type=pypi&per_page=100&page=1",
                200,
                [],
            ),
        ]
    )
    opener = ReplayOpener(cassette)
    forge = GitlabForge.connect(url="http://gitlab.local", token="tok", opener=opener)

    assert forge.admin.list_packages("livery", kind="python", repo="demo") == (
        PackageVersion(kind="python", name="livery_forge", version="0.9.0"),
    )
    assert (
        forge.admin.delete_package_version(
            "livery", "python", "livery-forge", "0.9.0", repo="demo"
        )
        is True
    )
    assert (
        forge.admin.delete_package_version(
            "livery", "python", "livery-forge", "0.9.0", repo="demo"
        )
        is False
    )
    opener.verify_exhausted()


def test_gitlab_admin_packages_absorb_301_redirect_on_deleted_project() -> None:
    base = "http://gitlab.local/api/v4"
    url = (
        f"{base}/projects/livery%2Fdemo/packages?package_type=pypi&per_page=100&page=1"
    )
    cassette = Cassette(
        [
            _exchange("GET", url, 301, {"message": "Moved Permanently"}),
            _exchange("GET", url, 301, {"message": "Moved Permanently"}),
        ]
    )
    opener = ReplayOpener(cassette)
    forge = GitlabForge.connect(url="http://gitlab.local", token="tok", opener=opener)

    assert forge.admin.list_packages("livery", kind="python", repo="demo") == ()
    assert (
        forge.admin.delete_package_version(
            "livery", "python", "livery-forge", "0.9.0", repo="demo"
        )
        is False
    )
    opener.verify_exhausted()


# --- GitHub runner token cassette tests --------------------------------------


def test_github_admin_runner_registration_tokens() -> None:
    base = "https://api.github.com"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange(
                "POST",
                f"{base}/orgs/liveryhq/actions/runners/registration-token",
                201,
                {"token": "gh-org-runner-tok"},
            ),
            _exchange(
                "POST",
                f"{base}/repos/liveryhq/livery/actions/runners/registration-token",
                201,
                {"token": "gh-repo-runner-tok"},
            ),
        ]
    )
    opener = ReplayOpener(cassette)
    forge = GithubForge.connect(token="tok", opener=opener)

    assert (
        forge.admin.runner_registration_token(owner="liveryhq") == "gh-org-runner-tok"
    )
    assert (
        forge.admin.runner_registration_token(owner="liveryhq", repo="livery")
        == "gh-repo-runner-tok"
    )
    opener.verify_exhausted()


def test_ensure_org_member_across_backends() -> None:
    # Refusals first: GitHub declines admin_users; FakeForge declines missing user.
    gh = GithubForge.connect(token="tok", opener=ReplayOpener(Cassette()))
    with pytest.raises(Unsupported, match="admin_users"):
        gh.admin.ensure_org_member("liveryhq", "alice")

    fake = FakeForge()
    with pytest.raises(ForgeError, match="no user 'ghost'"):
        fake.admin.ensure_org_member("livery", "ghost")
    fake.admin.ensure_user("alice", "alice@livery.local", "pw")
    fake.admin.ensure_org_member("livery", "alice")
    fake.admin.ensure_org_member("livery", "alice")
    assert "alice" in fake.members("livery")

    # Gitea adds to Owners team and refuses empty team list.
    gitea_base = "http://gitea.local/api/v1"
    gitea_cassette = Cassette()
    gitea_cassette.exchanges.extend(
        [
            _exchange("GET", f"{gitea_base}/orgs/empty/teams", 200, []),
            _exchange(
                "GET",
                f"{gitea_base}/orgs/livery/teams",
                200,
                [{"id": 7, "name": "Owners"}],
            ),
            _exchange("PUT", f"{gitea_base}/teams/7/members/alice", 204, None),
        ]
    )
    gitea_opener = ReplayOpener(gitea_cassette)
    gitea = GiteaForge.connect(
        url="http://gitea.local", token="tok", opener=gitea_opener
    )
    with pytest.raises(ForgeError, match="no teams"):
        gitea.admin.ensure_org_member("empty", "alice")
    gitea.admin.ensure_org_member("livery", "alice")
    gitea_opener.verify_exhausted()

    # GitLab adds user as Owner (access_level=50), absorbs 409, refuses unknown user.
    gl_base = "http://gitlab.local/api/v4"
    gl_cassette = Cassette()
    gl_cassette.exchanges.extend(
        [
            _exchange("GET", f"{gl_base}/users?username=ghost", 200, []),
            _exchange(
                "GET",
                f"{gl_base}/users?username=alice",
                200,
                [{"id": 42, "username": "alice"}],
            ),
            _exchange(
                "POST",
                f"{gl_base}/groups/livery/members",
                201,
                {"id": 42},
                request_body=json.dumps({"user_id": 42, "access_level": 50}),
            ),
            _exchange(
                "GET",
                f"{gl_base}/users?username=alice",
                200,
                [{"id": 42, "username": "alice"}],
            ),
            _exchange(
                "POST",
                f"{gl_base}/groups/livery/members",
                409,
                {"message": "Member already exists"},
                request_body=json.dumps({"user_id": 42, "access_level": 50}),
            ),
        ]
    )
    gl_opener = ReplayOpener(gl_cassette)
    gl = GitlabForge.connect(url="http://gitlab.local", token="tok", opener=gl_opener)
    with pytest.raises(ForgeError, match="no user 'ghost'"):
        gl.admin.ensure_org_member("livery", "ghost")
    gl.admin.ensure_org_member("livery", "alice")
    gl.admin.ensure_org_member("livery", "alice")
    gl_opener.verify_exhausted()
