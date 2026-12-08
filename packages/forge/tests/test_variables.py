"""Unit tests for ``Repository.variables`` across all backends and ``FakeForge``."""

from __future__ import annotations

import json

import pytest

from livery.forge import (
    ForgeError,
    GiteaForge,
    GithubForge,
    GitlabForge,
    Variables,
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


def test_github_variables_crud_and_404_handling() -> None:
    var_url = f"{_GH}/repos/acme/ws/actions/variables/LIVERY_SKIP_RUNNERS"
    create_url = f"{_GH}/repos/acme/ws/actions/variables"
    create_body = json.dumps(
        {"name": "LIVERY_SKIP_RUNNERS", "value": "macos-latest@2026-12-09T02:00:00Z"}
    )
    update_body = json.dumps(
        {
            "name": "LIVERY_SKIP_RUNNERS",
            "value": "macos-latest@2026-12-09T06:00:00Z",
        }
    )
    opener = ReplayOpener(
        Cassette(
            [
                # get missing -> None
                _exchange("GET", var_url, 404, '{"message": "Not Found"}'),
                # set create: probe 404 then POST
                _exchange("GET", var_url, 404, '{"message": "Not Found"}'),
                _exchange("POST", create_url, 201, "", request_body=create_body),
                # get existing -> value
                _exchange(
                    "GET",
                    var_url,
                    200,
                    json.dumps(
                        {
                            "name": "LIVERY_SKIP_RUNNERS",
                            "value": "macos-latest@2026-12-09T02:00:00Z",
                        }
                    ),
                ),
                # set update: probe 200 then PATCH
                _exchange(
                    "GET",
                    var_url,
                    200,
                    json.dumps(
                        {
                            "name": "LIVERY_SKIP_RUNNERS",
                            "value": "macos-latest@2026-12-09T02:00:00Z",
                        }
                    ),
                ),
                _exchange("PATCH", var_url, 204, "", request_body=update_body),
                # delete existing and delete absent (404 idempotent)
                _exchange("DELETE", var_url, 204, ""),
                _exchange("DELETE", var_url, 404, '{"message": "Not Found"}'),
                # non-404 error propagates
                _exchange("GET", var_url, 403, '{"message": "Forbidden"}'),
            ]
        )
    )
    variables: Variables = (
        GithubForge(_GH, token="t", opener=opener).repository("acme", "ws").variables
    )
    assert variables.get("LIVERY_SKIP_RUNNERS") is None
    variables.set("LIVERY_SKIP_RUNNERS", "macos-latest@2026-12-09T02:00:00Z")
    assert variables.get("LIVERY_SKIP_RUNNERS") == "macos-latest@2026-12-09T02:00:00Z"
    variables.set("LIVERY_SKIP_RUNNERS", "macos-latest@2026-12-09T06:00:00Z")
    variables.delete("LIVERY_SKIP_RUNNERS")
    variables.delete("LIVERY_SKIP_RUNNERS")
    with pytest.raises(ForgeError, match="Forbidden") as exc:
        variables.get("LIVERY_SKIP_RUNNERS")
    assert exc.value.status == 403
    opener.verify_exhausted()


def test_gitlab_variables_crud_plain_unprotected_and_404_handling() -> None:
    var_url = f"{_GL}/projects/acme%2Fws/variables/LIVERY_SKIP_RUNNERS"
    create_url = f"{_GL}/projects/acme%2Fws/variables"
    create_body = json.dumps(
        {
            "key": "LIVERY_SKIP_RUNNERS",
            "value": "macos-latest@2026-12-09T02:00:00Z",
            "masked": False,
            "protected": False,
        }
    )
    update_body = json.dumps(
        {
            "key": "LIVERY_SKIP_RUNNERS",
            "value": "macos-latest@2026-12-09T06:00:00Z",
            "masked": False,
            "protected": False,
        }
    )
    gl_first = json.dumps(
        {"key": "LIVERY_SKIP_RUNNERS", "value": "macos-latest@2026-12-09T02:00:00Z"}
    )
    gl_second = json.dumps(
        {"key": "LIVERY_SKIP_RUNNERS", "value": "macos-latest@2026-12-09T06:00:00Z"}
    )
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", var_url, 404, '{"message": "404 Variable Not Found"}'),
                _exchange("GET", var_url, 404, '{"message": "404 Variable Not Found"}'),
                _exchange(
                    "POST",
                    create_url,
                    201,
                    gl_first,
                    request_body=create_body,
                ),
                _exchange("GET", var_url, 200, gl_first),
                _exchange("GET", var_url, 200, gl_first),
                _exchange(
                    "PUT",
                    var_url,
                    200,
                    gl_second,
                    request_body=update_body,
                ),
                _exchange("DELETE", var_url, 204, ""),
                _exchange(
                    "DELETE", var_url, 404, '{"message": "404 Variable Not Found"}'
                ),
            ]
        )
    )
    variables: Variables = (
        GitlabForge(_GL, token="t", opener=opener).repository("acme", "ws").variables
    )
    assert variables.get("LIVERY_SKIP_RUNNERS") is None
    variables.set("LIVERY_SKIP_RUNNERS", "macos-latest@2026-12-09T02:00:00Z")
    assert variables.get("LIVERY_SKIP_RUNNERS") == "macos-latest@2026-12-09T02:00:00Z"
    variables.set("LIVERY_SKIP_RUNNERS", "macos-latest@2026-12-09T06:00:00Z")
    variables.delete("LIVERY_SKIP_RUNNERS")
    variables.delete("LIVERY_SKIP_RUNNERS")
    opener.verify_exhausted()


def test_gitea_variables_crud_and_404_handling() -> None:
    var_url = f"{_GT}/repos/acme/ws/actions/variables/LIVERY_SKIP_RUNNERS"
    create_body = json.dumps({"value": "macos-latest@2026-12-09T02:00:00Z"})
    update_body = json.dumps({"value": "macos-latest@2026-12-09T06:00:00Z"})
    opener = ReplayOpener(
        Cassette(
            [
                _exchange("GET", var_url, 404, '{"message": "variable not found"}'),
                _exchange("GET", var_url, 404, '{"message": "variable not found"}'),
                _exchange("POST", var_url, 201, "", request_body=create_body),
                _exchange(
                    "GET",
                    var_url,
                    200,
                    json.dumps(
                        {
                            "name": "LIVERY_SKIP_RUNNERS",
                            "data": "macos-latest@2026-12-09T02:00:00Z",
                        }
                    ),
                ),
                _exchange(
                    "GET",
                    var_url,
                    200,
                    json.dumps(
                        {
                            "name": "LIVERY_SKIP_RUNNERS",
                            "data": "macos-latest@2026-12-09T02:00:00Z",
                        }
                    ),
                ),
                _exchange("PUT", var_url, 204, "", request_body=update_body),
                _exchange("DELETE", var_url, 204, ""),
                _exchange("DELETE", var_url, 404, '{"message": "variable not found"}'),
            ]
        )
    )
    variables: Variables = (
        GiteaForge(_GT, token="t", opener=opener).repository("acme", "ws").variables
    )
    assert variables.get("LIVERY_SKIP_RUNNERS") is None
    variables.set("LIVERY_SKIP_RUNNERS", "macos-latest@2026-12-09T02:00:00Z")
    assert variables.get("LIVERY_SKIP_RUNNERS") == "macos-latest@2026-12-09T02:00:00Z"
    variables.set("LIVERY_SKIP_RUNNERS", "macos-latest@2026-12-09T06:00:00Z")
    variables.delete("LIVERY_SKIP_RUNNERS")
    variables.delete("LIVERY_SKIP_RUNNERS")
    opener.verify_exhausted()


def test_fake_variables_crud_and_missing_repo() -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "ws")
    assert repo.variables.get("LIVERY_SKIP_RUNNERS") is None
    repo.variables.set("LIVERY_SKIP_RUNNERS", "macos-latest@2026-12-09T02:00:00Z")
    assert (
        repo.variables.get("LIVERY_SKIP_RUNNERS") == "macos-latest@2026-12-09T02:00:00Z"
    )
    repo.variables.set("LIVERY_SKIP_RUNNERS", "windows-latest@2026-12-09T04:00:00Z")
    assert (
        repo.variables.get("LIVERY_SKIP_RUNNERS")
        == "windows-latest@2026-12-09T04:00:00Z"
    )
    repo.variables.delete("LIVERY_SKIP_RUNNERS")
    assert repo.variables.get("LIVERY_SKIP_RUNNERS") is None
    repo.variables.delete("LIVERY_SKIP_RUNNERS")

    missing = fake.repository("acme", "nope")
    with pytest.raises(ForgeError) as exc:
        missing.variables.get("LIVERY_SKIP_RUNNERS")
    assert exc.value.status == 404
