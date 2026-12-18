"""Scoped CI secrets and deployment environments across forges."""

from __future__ import annotations

import base64
import json

import pytest

from livery.forge import (
    EnvironmentConfig,
    GiteaForge,
    GithubForge,
    GitlabForge,
    RepoConfig,
    Unsupported,
)
from livery.forge.testing import VOLATILE, Cassette, Exchange, ReplayOpener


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


def test_github_creates_protected_env_and_distinguishes_scopes() -> None:
    nacl_public = pytest.importorskip("nacl.public")
    private = nacl_public.PrivateKey.generate()
    pub_b64 = base64.b64encode(bytes(private.public_key)).decode()

    base = "https://api.github.com"
    repo_url = f"{base}/repos/acme/ws"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange(
                "PUT",
                f"{repo_url}/environments/govern",
                200,
                {
                    "name": "govern",
                    "deployment_branch_policy": {
                        "protected_branches": True,
                        "custom_branch_policies": False,
                    },
                },
                request_body=json.dumps(
                    {
                        "deployment_branch_policy": {
                            "protected_branches": True,
                            "custom_branch_policies": False,
                        }
                    }
                ),
            ),
            _exchange(
                "GET",
                f"{repo_url}/environments/govern/secrets/public-key",
                200,
                {"key_id": "k1", "key": pub_b64},
            ),
            _exchange(
                "PUT",
                f"{repo_url}/environments/govern/secrets/FORGE_ADMIN_TOKEN",
                204,
                {},
                request_body=VOLATILE,
            ),
            _exchange(
                "GET",
                f"{repo_url}/environments?per_page=100&page=1",
                200,
                {
                    "environments": [
                        {
                            "name": "govern",
                            "deployment_branch_policy": {
                                "protected_branches": True,
                                "custom_branch_policies": False,
                            },
                        },
                        {
                            "name": "open-env",
                            "deployment_branch_policy": None,
                        },
                    ]
                },
            ),
            _exchange(
                "GET",
                f"{repo_url}/actions/secrets?per_page=100&page=1",
                200,
                {"secrets": [{"name": "LEAKY_REPO_SECRET"}]},
            ),
            _exchange(
                "GET",
                f"{repo_url}/environments/govern",
                200,
                {
                    "name": "govern",
                    "deployment_branch_policy": {
                        "protected_branches": True,
                        "custom_branch_policies": False,
                    },
                },
            ),
            _exchange(
                "GET",
                f"{repo_url}/environments/govern/secrets?per_page=100&page=1",
                200,
                {"secrets": [{"name": "FORGE_ADMIN_TOKEN"}]},
            ),
        ]
    )
    opener = ReplayOpener(cassette, secrets=("dummy",))
    forge = GithubForge(base, token="dummy", opener=opener)
    assert forge.supports("scoped_secrets") is True
    repo = forge.repository("acme", "ws")
    repo.configure(
        RepoConfig(
            environments=(
                EnvironmentConfig(name="govern", protected_branches_only=True),
            ),
            environment_secrets={"govern": {"FORGE_ADMIN_TOKEN": "top-secret-value"}},
        )
    )
    envs = {env.name: env for env in repo.environments()}
    assert envs["govern"].protected_branches_only is True
    assert envs["open-env"].protected_branches_only is False

    repo_secrets = repo.secret_names()
    assert len(repo_secrets) == 1
    assert repo_secrets[0].name == "LEAKY_REPO_SECRET"
    assert repo_secrets[0].environment == ""
    assert repo_secrets[0].protected is False

    env_secrets = repo.secret_names(environment="govern")
    assert len(env_secrets) == 1
    assert env_secrets[0].name == "FORGE_ADMIN_TOKEN"
    assert env_secrets[0].environment == "govern"
    assert env_secrets[0].protected is True
    opener.verify_exhausted()


def test_gitlab_stores_environment_secrets_as_protected_variables() -> None:
    base = "http://gitlab.local/api/v4"
    project = f"{base}/projects/acme%2Fws"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange("GET", f"{project}/variables/FORGE_ADMIN_TOKEN", 404, {}),
            _exchange(
                "POST",
                f"{project}/variables",
                201,
                {"key": "FORGE_ADMIN_TOKEN", "protected": True, "masked": True},
                request_body=json.dumps(
                    {
                        "key": "FORGE_ADMIN_TOKEN",
                        "value": "glpat-validtoken1234",
                        "masked": True,
                        "protected": True,
                    }
                ),
            ),
            _exchange(
                "GET",
                f"{project}/variables?per_page=100",
                200,
                [
                    {"key": "FORGE_ADMIN_TOKEN", "protected": True},
                    {"key": "PLAIN_VAR", "protected": False},
                ],
            ),
            _exchange(
                "GET",
                f"{project}/variables?per_page=100",
                200,
                [
                    {"key": "FORGE_ADMIN_TOKEN", "protected": True},
                    {"key": "PLAIN_VAR", "protected": False},
                ],
            ),
        ]
    )
    opener = ReplayOpener(cassette, secrets=("dummy",))
    forge = GitlabForge(base, token="dummy", opener=opener)
    assert forge.supports("scoped_secrets") is True
    repo = forge.repository("acme", "ws")
    repo.configure(
        RepoConfig(
            environments=(
                EnvironmentConfig(name="govern", protected_branches_only=True),
            ),
            environment_secrets={
                "govern": {"FORGE_ADMIN_TOKEN": "glpat-validtoken1234"}
            },
        )
    )
    assert repo.environments() == ()
    all_vars = {item.name: item for item in repo.secret_names()}
    assert all_vars["FORGE_ADMIN_TOKEN"].protected is True
    assert all_vars["PLAIN_VAR"].protected is False
    scoped = repo.secret_names(environment="govern")
    assert [item.name for item in scoped] == ["FORGE_ADMIN_TOKEN"]
    opener.verify_exhausted()


def test_gitea_refuses_scoped_secrets_before_acting_and_lists_repo_secrets() -> None:
    base = "http://gitea.local/api/v1"
    repo_url = f"{base}/repos/acme/ws"
    cassette = Cassette()
    cassette.exchanges.append(
        _exchange(
            "GET",
            f"{repo_url}/actions/secrets",
            200,
            [{"name": "FORGE_ADMIN_TOKEN"}],
        )
    )
    opener = ReplayOpener(cassette, secrets=("dummy",))
    forge = GiteaForge(base, token="dummy", opener=opener)
    assert forge.supports("scoped_secrets") is False
    repo = forge.repository("acme", "ws")
    with pytest.raises(Unsupported) as caught:
        repo.configure(
            RepoConfig(
                environments=(
                    EnvironmentConfig(name="govern", protected_branches_only=True),
                )
            )
        )
    assert "scoped_secrets" in str(caught.value)
    assert repo.environments() == ()
    assert repo.secret_names(environment="govern") == ()
    found = repo.secret_names()
    assert len(found) == 1
    assert found[0].name == "FORGE_ADMIN_TOKEN"
    assert found[0].protected is False
    opener.verify_exhausted()


def test_github_delete_secret_repo_and_environment_and_404_idempotent() -> None:
    base = "https://api.github.com"
    repo_url = f"{base}/repos/acme/ws"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange("DELETE", f"{repo_url}/actions/secrets/PYPI_TOKEN", 204, {}),
            _exchange("DELETE", f"{repo_url}/actions/secrets/ABSENT", 404, {}),
            _exchange(
                "DELETE",
                f"{repo_url}/environments/pypi/secrets/PYPI_TOKEN",
                204,
                {},
            ),
            _exchange(
                "DELETE",
                f"{repo_url}/environments/pypi/secrets/ABSENT",
                404,
                {},
            ),
        ]
    )
    opener = ReplayOpener(cassette, secrets=("dummy",))
    forge = GithubForge(base, token="dummy", opener=opener)
    repo = forge.repository("acme", "ws")
    repo.delete_secret("PYPI_TOKEN")
    repo.delete_secret("ABSENT")
    repo.delete_secret("PYPI_TOKEN", environment="pypi")
    repo.delete_secret("ABSENT", environment="pypi")
    opener.verify_exhausted()


def test_gitea_delete_secret_repo_idempotent_and_refuses_environment() -> None:
    base = "http://gitea.local/api/v1"
    repo_url = f"{base}/repos/acme/ws"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange("DELETE", f"{repo_url}/actions/secrets/PYPI_TOKEN", 204, {}),
            _exchange("DELETE", f"{repo_url}/actions/secrets/ABSENT", 404, {}),
        ]
    )
    opener = ReplayOpener(cassette, secrets=("dummy",))
    forge = GiteaForge(base, token="dummy", opener=opener)
    repo = forge.repository("acme", "ws")
    with pytest.raises(Unsupported, match="scoped_secrets"):
        repo.delete_secret("PYPI_TOKEN", environment="pypi")
    repo.delete_secret("PYPI_TOKEN")
    repo.delete_secret("ABSENT")
    opener.verify_exhausted()


def test_gitlab_delete_secret_is_idempotent() -> None:
    base = "http://gitlab.local/api/v4"
    project = f"{base}/projects/acme%2Fws"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange("DELETE", f"{project}/variables/PYPI_TOKEN", 204, {}),
            _exchange("DELETE", f"{project}/variables/ABSENT", 404, {}),
        ]
    )
    opener = ReplayOpener(cassette, secrets=("dummy",))
    forge = GitlabForge(base, token="dummy", opener=opener)
    repo = forge.repository("acme", "ws")
    repo.delete_secret("PYPI_TOKEN", environment="pypi")
    repo.delete_secret("ABSENT")
    opener.verify_exhausted()


def test_fake_forge_delete_secret_covers_all_scopes_and_idempotence() -> None:
    from typing import get_args

    from livery.forge import Capability
    from livery.forge.testing import FakeForge

    fake = FakeForge()
    fake.create_repo("acme", "ws")
    repo = fake.repository("acme", "ws")
    repo.configure(
        RepoConfig(
            secrets={"LEGACY": "v1"},
            environments=(
                EnvironmentConfig(name="pypi", protected_branches_only=True),
            ),
            environment_secrets={"pypi": {"PYPI_TOKEN": "v2"}},
        )
    )
    repo.delete_secret("LEGACY")
    repo.delete_secret("LEGACY")  # idempotent
    assert repo.secret_names() == ()

    repo.delete_secret("PYPI_TOKEN", environment="pypi")
    repo.delete_secret("PYPI_TOKEN", environment="pypi")  # idempotent
    repo.delete_secret("ABSENT", environment="missing-env")  # idempotent
    assert repo.secret_names(environment="pypi") == ()

    without_scoped = tuple(
        cap for cap in get_args(Capability) if cap != "scoped_secrets"
    )
    no_scoped = FakeForge(capabilities=without_scoped)
    no_scoped.create_repo("acme", "ws")
    gitea_like = no_scoped.repository("acme", "ws")
    with pytest.raises(Unsupported, match="scoped_secrets"):
        gitea_like.delete_secret("PYPI_TOKEN", environment="pypi")


def test_secret_names_and_environments_raise_on_403_across_forges() -> None:
    """403 on secret_names() or environments() raises ForgeError instead of ()."""
    from livery.forge import ForgeError

    gh_base = "https://api.github.com"
    gh_repo_url = f"{gh_base}/repos/acme/ws"
    gh_cassette = Cassette()
    gh_cassette.exchanges.extend(
        [
            _exchange(
                "GET",
                f"{gh_repo_url}/environments?per_page=100&page=1",
                403,
                {"message": "denied"},
            ),
            _exchange(
                "GET",
                f"{gh_repo_url}/actions/secrets?per_page=100&page=1",
                403,
                {"message": "denied"},
            ),
            _exchange(
                "GET",
                f"{gh_repo_url}/environments/govern",
                200,
                {
                    "name": "govern",
                    "deployment_branch_policy": {"protected_branches": True},
                },
            ),
            _exchange(
                "GET",
                f"{gh_repo_url}/environments/govern/secrets?per_page=100&page=1",
                403,
                {"message": "denied"},
            ),
        ]
    )
    gh_opener = ReplayOpener(gh_cassette, secrets=("dummy",))
    gh_repo = GithubForge(gh_base, token="dummy", opener=gh_opener).repository(
        "acme", "ws"
    )
    with pytest.raises(ForgeError) as err_envs:
        gh_repo.environments()
    assert err_envs.value.status == 403
    with pytest.raises(ForgeError) as err_repo_sec:
        gh_repo.secret_names()
    assert err_repo_sec.value.status == 403
    with pytest.raises(ForgeError) as err_env_sec:
        gh_repo.secret_names(environment="govern")
    assert err_env_sec.value.status == 403
    gh_opener.verify_exhausted()

    gt_base = "http://gitea.local/api/v1"
    gt_cassette = Cassette()
    gt_cassette.exchanges.append(
        _exchange(
            "GET",
            f"{gt_base}/repos/acme/ws/actions/secrets",
            403,
            {"message": "denied"},
        )
    )
    gt_opener = ReplayOpener(gt_cassette, secrets=("dummy",))
    gt_repo = GiteaForge(gt_base, token="dummy", opener=gt_opener).repository(
        "acme", "ws"
    )
    with pytest.raises(ForgeError) as err_gt:
        gt_repo.secret_names()
    assert err_gt.value.status == 403
    gt_opener.verify_exhausted()

    gl_base = "http://gitlab.local/api/v4"
    gl_cassette = Cassette()
    gl_cassette.exchanges.append(
        _exchange(
            "GET",
            f"{gl_base}/projects/acme%2Fws/variables?per_page=100",
            403,
            {"message": "denied"},
        )
    )
    gl_opener = ReplayOpener(gl_cassette, secrets=("dummy",))
    gl_repo = GitlabForge(gl_base, token="dummy", opener=gl_opener).repository(
        "acme", "ws"
    )
    with pytest.raises(ForgeError) as err_gl:
        gl_repo.secret_names()
    assert err_gl.value.status == 403
    gl_opener.verify_exhausted()


def test_download_asset_omits_credentials_for_foreign_hosts_on_gitlab_and_gitea() -> (
    None
):
    """Foreign-host asset downloads never carry forge tokens; same-origin still do."""
    import urllib.request
    from email.message import Message
    from typing import Any

    seen: list[tuple[str, dict[str, str]]] = []

    class _StubResp:
        def __init__(self, body: bytes) -> None:
            self._body = body
            self.status = 200
            self.headers = Message()

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _StubResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class _RecordingOpener:
        def __init__(self, payloads: dict[str, bytes]) -> None:
            self._payloads = payloads

        def open(self, request: urllib.request.Request, timeout: float = 30.0) -> Any:
            del timeout
            hdrs = {k.lower(): v for k, v in request.header_items()}
            seen.append((request.full_url, hdrs))
            return _StubResp(self._payloads[request.full_url])

    # GitLab: foreign asset (including deceptive /-/project/.../uploads/ path) sends
    # zero PRIVATE-TOKEN headers; same-origin asset sends PRIVATE-TOKEN.
    gl_base = "http://gitlab.local/api/v4"
    gl_rel_url = f"{gl_base}/projects/acme%2Fws/releases/v1.0"
    gl_links_url = f"{gl_base}/projects/acme%2Fws/releases/v1.0/assets/links"
    gl_foreign_url = "https://cdn.other.example/pkg-1.0.whl"
    gl_tricky_foreign_url = (
        "https://attacker.example/-/project/99/uploads/secret/leak.whl"
    )
    gl_same_url = "http://gitlab.local/downloads/pkg-1.0.whl"
    gl_opener = _RecordingOpener(
        {
            gl_rel_url: json.dumps({"tag_name": "v1.0"}).encode("utf-8"),
            gl_links_url: json.dumps(
                [
                    {"id": 1, "name": "foreign.whl", "url": gl_foreign_url},
                    {"id": 2, "name": "tricky.whl", "url": gl_tricky_foreign_url},
                    {"id": 3, "name": "local.whl", "url": gl_same_url},
                ]
            ).encode("utf-8"),
            gl_foreign_url: b"foreign-bytes",
            gl_tricky_foreign_url: b"tricky-bytes",
            gl_same_url: b"local-bytes",
        }
    )
    gl_repo = GitlabForge(gl_base, token="gl-secret-tok", opener=gl_opener).repository(
        "acme", "ws"
    )
    assert gl_repo.release.download_asset("v1.0", "foreign.whl") == b"foreign-bytes"
    assert gl_repo.release.download_asset("v1.0", "tricky.whl") == b"tricky-bytes"
    assert gl_repo.release.download_asset("v1.0", "local.whl") == b"local-bytes"
    by_url = dict(seen)
    assert "private-token" not in by_url[gl_foreign_url]
    assert "authorization" not in by_url[gl_foreign_url]
    assert "private-token" not in by_url[gl_tricky_foreign_url]
    assert by_url[gl_same_url].get("private-token") == "gl-secret-tok"

    # Gitea: foreign attachment URL sends zero Authorization headers; same-origin does.
    seen.clear()
    gt_base = "http://gitea.local/api/v1"
    gt_rel_url = f"{gt_base}/repos/acme/ws/releases/tags/v1.0"
    gt_assets_url = f"{gt_base}/repos/acme/ws/releases/7/assets"
    gt_foreign_url = "https://cdn.other.example/gitea-pkg.whl"
    gt_same_url = "http://gitea.local/attachments/gitea-pkg.whl"
    gt_opener = _RecordingOpener(
        {
            gt_rel_url: json.dumps({"id": 7, "tag_name": "v1.0"}).encode("utf-8"),
            gt_assets_url: json.dumps(
                [
                    {
                        "id": 11,
                        "name": "foreign.whl",
                        "browser_download_url": gt_foreign_url,
                        "size": 13,
                    },
                    {
                        "id": 12,
                        "name": "local.whl",
                        "browser_download_url": gt_same_url,
                        "size": 11,
                    },
                ]
            ).encode("utf-8"),
            gt_foreign_url: b"foreign-bytes",
            gt_same_url: b"local-bytes",
        }
    )
    gt_repo = GiteaForge(gt_base, token="gt-secret-tok", opener=gt_opener).repository(
        "acme", "ws"
    )
    assert gt_repo.release.download_asset("v1.0", "foreign.whl") == b"foreign-bytes"
    assert gt_repo.release.download_asset("v1.0", "local.whl") == b"local-bytes"
    gt_by_url = dict(seen)
    assert "authorization" not in gt_by_url[gt_foreign_url]
    assert gt_by_url[gt_same_url].get("authorization") == "token gt-secret-tok"
