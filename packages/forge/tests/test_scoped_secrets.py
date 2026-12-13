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
                f"{repo_url}/environments",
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
                f"{repo_url}/actions/secrets",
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
                f"{repo_url}/environments/govern/secrets",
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
