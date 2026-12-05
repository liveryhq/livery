"""Repository forking across backends and live fork-PR CI conformance."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from forge_rig import rig_credentials
from livery.forge import (
    ForgeError,
    GiteaForge,
    GithubForge,
    GitlabForge,
    RepoConfig,
)
from livery.forge.testing import Cassette, Exchange, FakeForge, ReplayOpener

LIVE = os.environ.get("FORGE_LIVE") == "1"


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


# --- Deterministic unit & cassette tests (refusals first) --------------------


def test_fake_fork_repo_refuses_missing_source_and_duplicate_target() -> None:
    fake = FakeForge(user="contrib")
    with pytest.raises(ForgeError) as missing:
        fake.fork_repo("upstream", "demo")
    assert missing.value.status == 404

    upstream = fake.create_repo("upstream", "demo", private=False)
    main_sha = fake.push("upstream", "demo", "main")
    forked = fake.fork_repo("upstream", "demo")
    assert forked.owner == "contrib"
    assert forked.name == "demo"
    assert fake._repos[("contrib", "demo")].branches["main"] == main_sha
    assert upstream.owner == "upstream"

    with pytest.raises(ForgeError) as dup:
        fake.fork_repo("upstream", "demo")
    assert dup.value.status == 409

    org_fork = fake.fork_repo("upstream", "demo", into="my-org")
    assert org_fork.owner == "my-org" and org_fork.name == "demo"


def test_github_fork_repo_cassette() -> None:
    base = "https://api.github.com"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange(
                "POST",
                f"{base}/repos/upstream/demo/forks",
                202,
                {"name": "demo", "owner": {"login": "contrib"}},
                request_body="{}",
            ),
            _exchange("GET", f"{base}/user", 200, {"login": "contrib"}),
            _exchange(
                "POST",
                f"{base}/repos/upstream/demo/forks",
                202,
                {"name": "demo", "owner": {"login": "contrib-org"}},
                request_body=json.dumps({"organization": "contrib-org"}),
            ),
        ]
    )
    forge = GithubForge.connect(token="tok", opener=ReplayOpener(cassette))
    fork = forge.fork_repo("upstream", "demo")
    assert fork.owner == "contrib" and fork.name == "demo"
    org_fork = forge.fork_repo("upstream", "demo", into="contrib-org")
    assert org_fork.owner == "contrib-org" and org_fork.name == "demo"


def test_gitea_fork_repo_cassette() -> None:
    base = "http://gitea.local/api/v1"
    cassette = Cassette()
    cassette.exchanges.append(
        _exchange(
            "POST",
            f"{base}/repos/upstream/demo/forks",
            202,
            {"name": "demo", "owner": {"login": "contrib"}},
            request_body="{}",
        )
    )
    forge = GiteaForge.connect(
        url="http://gitea.local", token="tok", opener=ReplayOpener(cassette)
    )
    fork = forge.fork_repo("upstream", "demo")
    assert fork.owner == "contrib" and fork.name == "demo"


def test_gitlab_fork_repo_polls_async_import_cassette(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("livery.forge._gitlab.time.sleep", lambda _s: None)
    base = "http://gitlab.local/api/v4"
    cassette = Cassette()
    cassette.exchanges.extend(
        [
            _exchange(
                "POST",
                f"{base}/projects/upstream%2Fdemo/fork",
                201,
                {
                    "path": "demo",
                    "namespace": {"full_path": "contrib"},
                    "import_status": "started",
                },
                request_body="{}",
            ),
            _exchange(
                "GET",
                f"{base}/projects/contrib%2Fdemo",
                200,
                {"path": "demo", "import_status": "finished"},
            ),
        ]
    )
    forge = GitlabForge.connect(
        url="http://gitlab.local", token="tok", opener=ReplayOpener(cassette)
    )
    fork = forge.fork_repo("upstream", "demo")
    assert fork.owner == "contrib" and fork.name == "demo"


# --- Live fork-PR conformance against local Gitea and GitLab CE containers ---


def _http(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    raw = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=raw, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if raw is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = body
        return err.code, parsed


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.mark.skipif(not LIVE, reason="set FORGE_LIVE=1 for local container e2e")
def test_live_gitea_fork_pr_ci_isolation() -> None:
    """Live Gitea fork PR: artifacts pass, secrets withheld, zero upstream refs."""
    env = rig_credentials()
    if "GITEA_TOKEN" not in env:
        pytest.skip("no local Gitea credentials: run `fm forge.dev.up`")
    url = env["GITEA_URL"].rstrip("/")
    admin_tok = env["GITEA_TOKEN"]
    admin = GiteaForge.connect(url=url, token=admin_tok)
    admin_user = admin.whoami()

    contrib_user = "contrib"
    contrib_pass = "ContribPass123!"
    hdr_admin = {"Authorization": f"token {admin_tok}"}
    _http(
        f"{url}/api/v1/admin/users",
        method="POST",
        headers=hdr_admin,
        data={
            "username": contrib_user,
            "email": "contrib@example.local",
            "password": contrib_pass,
            "must_change_password": False,
            "visibility": "public",
        },
    )
    basic = base64.b64encode(f"{contrib_user}:{contrib_pass}".encode()).decode()
    st, tok_body = _http(
        f"{url}/api/v1/users/{contrib_user}/tokens",
        method="POST",
        headers={"Authorization": f"Basic {basic}"},
        data={
            "name": f"fork-e2e-{int(time.time())}",
            "scopes": ["write:repository", "write:user"],
        },
    )
    assert st == 201, tok_body
    contrib_tok = tok_body["sha1"]
    contrib = GiteaForge.connect(url=url, token=contrib_tok)

    repo_name = f"conf-fork-pr-{int(time.time())}"
    upstream = admin.create_repo(admin_user, repo_name, private=False)
    try:
        upstream.configure(
            RepoConfig(secrets={"FORGE_ADMIN_TOKEN": "sentinel-gitea-secret"})
        )
        workflow = """\
name: CI
on:
  pull_request:
    branches: [main]
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Verify fork isolation and write leg artifact
        env:
          ADMIN_SECRET: ${{ secrets.FORGE_ADMIN_TOKEN }}
        run: |
          python3 - <<'PY'
          import json, os, pathlib
          assert os.environ.get("ADMIN_SECRET", "") == "", "FORGE_ADMIN_TOKEN leaked"
          ev = pathlib.Path(os.environ["GITHUB_EVENT_PATH"]).read_text()
          payload = json.loads(ev)
          pr = payload["pull_request"]
          assert pr["head"]["repo"]["full_name"] != pr["base"]["repo"]["full_name"]
          leg = pathlib.Path(".workshop/run-legs/check-ubuntu-latest-3-14")
          leg.mkdir(parents=True, exist_ok=True)
          (leg / "row.json").write_text(json.dumps({"schema": 1, "ok": True}))
          PY
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: run-legs-ubuntu-latest-3.14
          path: |
            .workshop/run-legs
          if-no-files-found: ignore
          include-hidden-files: true
          retention-days: 1
  gate:
    needs: [check]
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/download-artifact@v4
        continue-on-error: true
        with:
          pattern: run-legs*
          path: .workshop/run-legs
          merge-multiple: true
      - name: Verify artifact and secret withholding
        env:
          ADMIN_SECRET: ${{ secrets.FORGE_ADMIN_TOKEN }}
        run: |
          python3 - <<'PY'
          import json, os, pathlib
          assert os.environ.get("ADMIN_SECRET", "") == "", "FORGE_ADMIN_TOKEN leaked"
          data = json.loads(
              pathlib.Path(".workshop/run-legs/check-ubuntu-latest-3-14/row.json").read_text()
          )
          assert data["ok"] is True
          PY
"""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "upstream"
            auth = url.replace("http://", f"http://{admin_user}:{admin_tok}@")
            _git(Path(td), "clone", f"{auth}/{admin_user}/{repo_name}.git", str(work))
            _git(work, "config", "user.name", "Admin")
            _git(work, "config", "user.email", "admin@example.local")
            wf = work / ".gitea" / "workflows" / "ci.yml"
            wf.parent.mkdir(parents=True)
            wf.write_text(workflow)
            _git(work, "add", ".")
            _git(work, "commit", "-m", "seed fork-pr workflow")
            _git(work, "push", "origin", "HEAD:main")

        contrib.fork_repo(admin_user, repo_name)
        with tempfile.TemporaryDirectory() as td:
            fwork = Path(td) / "fork"
            fauth = url.replace("http://", f"http://{contrib_user}:{contrib_tok}@")
            _git(
                Path(td), "clone", f"{fauth}/{contrib_user}/{repo_name}.git", str(fwork)
            )
            _git(fwork, "config", "user.name", "Contrib")
            _git(fwork, "config", "user.email", "contrib@example.local")
            _git(fwork, "checkout", "-b", "feat/fork-e2e")
            (fwork / "contrib.txt").write_text("hello from fork\n")
            _git(fwork, "add", "contrib.txt")
            _git(fwork, "commit", "-m", "feat: fork change")
            head_sha = _git(fwork, "rev-parse", "HEAD")
            _git(fwork, "push", "origin", "feat/fork-e2e")

        st, pr_data = _http(
            f"{url}/api/v1/repos/{admin_user}/{repo_name}/pulls",
            method="POST",
            headers={"Authorization": f"token {contrib_tok}"},
            data={
                "head": f"{contrib_user}:feat/fork-e2e",
                "base": "main",
                "title": "feat: fork change",
                "body": "",
            },
        )
        assert st == 201, pr_data
        pr_num = pr_data["number"]

        deadline = time.monotonic() + 180
        approved = False
        run_found = None
        while time.monotonic() < deadline:
            runs = upstream.checks.runs(head_sha=head_sha) or upstream.checks.runs(
                limit=5
            )
            if runs:
                run_found = runs[0]
                if not approved and run_found.status == "queued":
                    _http(
                        f"{url}/api/v1/repos/{admin_user}/{repo_name}/actions/runs/{run_found.id}/approve",
                        method="POST",
                        headers=hdr_admin,
                    )
                    approved = True
                if run_found.status == "completed":
                    break
            time.sleep(2)
        assert run_found is not None and run_found.conclusion == "success", run_found

        refs_out = _git(
            Path("."),
            "ls-remote",
            f"{url.replace('http://', f'http://{admin_user}:{admin_tok}@')}/{admin_user}/{repo_name}.git",
        )
        assert not [
            ln
            for ln in refs_out.splitlines()
            if "refs/workshop/" in ln or "refs/livery/" in ln
        ]
        upstream.pr.merge_now(pr_num, title="feat: fork change")
        merged = upstream.pr.get(pr_num)
        assert merged is not None and merged.merged
    finally:
        contrib.delete_repo(contrib_user, repo_name)
        admin.delete_repo(admin_user, repo_name)


@pytest.mark.skipif(not LIVE, reason="set FORGE_LIVE=1 for local container e2e")
def test_live_gitlab_fork_mr_ci_isolation() -> None:
    """Live GitLab CE fork MR: artifacts pass, protected vars withheld."""
    env = rig_credentials()
    if "GITLAB_TOKEN" not in env:
        pytest.skip("no local GitLab credentials: run `fm forge.dev.up`")
    url = env["GITLAB_URL"].rstrip("/")
    admin_tok = env["GITLAB_TOKEN"]
    admin = GitlabForge.connect(url=url, token=admin_tok)
    admin_user = admin.whoami()
    hdr_admin = {"PRIVATE-TOKEN": admin_tok}

    contrib_user = "contrib"
    st, users = _http(f"{url}/api/v4/users?username={contrib_user}", headers=hdr_admin)
    if st == 200 and users:
        uid = users[0]["id"]
    else:
        st, udata = _http(
            f"{url}/api/v4/users",
            method="POST",
            headers=hdr_admin,
            data={
                "username": contrib_user,
                "name": "Contrib User",
                "email": "contrib@example.local",
                "password": "xK9#mP2!vQ7$nR4z",
                "skip_confirmation": True,
                "admin": False,
            },
        )
        assert st == 201, udata
        uid = udata["id"]
    st, pat = _http(
        f"{url}/api/v4/users/{uid}/personal_access_tokens",
        method="POST",
        headers=hdr_admin,
        data={
            "name": f"fork-e2e-{int(time.time())}",
            "scopes": ["api", "read_repository", "write_repository"],
        },
    )
    assert st == 201, pat
    contrib_tok = pat["token"]
    contrib = GitlabForge.connect(url=url, token=contrib_tok)

    repo_name = f"conf-fork-mr-{int(time.time())}"
    upstream = admin.create_repo(admin_user, repo_name, private=False)
    try:
        upstream.configure(
            RepoConfig(
                environment_secrets={
                    "govern": {"FORGE_ADMIN_TOKEN": "sentinel-gitlab-secret"}
                }
            )
        )
        ci_yml = """\
stages:
  - check
  - gate

check:
  stage: check
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
  script:
    - |
      python3 - <<'PY'
      import json, os, pathlib
      assert os.environ.get("FORGE_ADMIN_TOKEN", "") == "", "protected var leaked"
      src = os.environ.get("CI_MERGE_REQUEST_SOURCE_PROJECT_PATH", "")
      target = os.environ.get("CI_MERGE_REQUEST_PROJECT_PATH", "")
      assert src and target and src != target
      leg = pathlib.Path(".workshop/run-legs/check-ubuntu-latest-3-14")
      leg.mkdir(parents=True, exist_ok=True)
      (leg / "row.json").write_text(json.dumps({"schema": 1, "ok": True}))
      PY
  artifacts:
    paths:
      - .workshop/run-legs
    when: always
    expire_in: 1 day

gate:
  stage: gate
  needs:
    - job: check
      artifacts: true
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
  script:
    - |
      python3 - <<'PY'
      import json, os, pathlib
      assert os.environ.get("FORGE_ADMIN_TOKEN", "") == "", "protected var leaked"
      data = json.loads(
          pathlib.Path(".workshop/run-legs/check-ubuntu-latest-3-14/row.json").read_text()
      )
      assert data["ok"] is True
      PY
"""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "upstream"
            auth = url.replace("http://", f"http://oauth2:{admin_tok}@")
            _git(Path(td), "clone", f"{auth}/{admin_user}/{repo_name}.git", str(work))
            _git(work, "config", "user.name", "Admin")
            _git(work, "config", "user.email", "admin@example.local")
            (work / ".gitlab-ci.yml").write_text(ci_yml)
            _git(work, "add", ".")
            _git(work, "commit", "-m", "seed gitlab fork-mr workflow")
            _git(work, "push", "origin", "HEAD:main")

        fork = contrib.fork_repo(admin_user, repo_name)
        up_enc = urllib.parse.quote(f"{admin_user}/{repo_name}", safe="")
        fk_enc = urllib.parse.quote(f"{contrib_user}/{repo_name}", safe="")
        _, up_proj = _http(f"{url}/api/v4/projects/{up_enc}", headers=hdr_admin)
        _, fk_proj = _http(
            f"{url}/api/v4/projects/{fk_enc}",
            headers={"PRIVATE-TOKEN": contrib_tok},
        )

        with tempfile.TemporaryDirectory() as td:
            fwork = Path(td) / "fork"
            fauth = url.replace("http://", f"http://oauth2:{contrib_tok}@")
            _git(
                Path(td), "clone", f"{fauth}/{contrib_user}/{repo_name}.git", str(fwork)
            )
            _git(fwork, "config", "user.name", "Contrib")
            _git(fwork, "config", "user.email", "contrib@example.local")
            _git(fwork, "checkout", "-b", "feat/fork-e2e")
            (fwork / "contrib.txt").write_text("hello from fork\n")
            _git(fwork, "add", "contrib.txt")
            _git(fwork, "commit", "-m", "feat: fork mr change")
            head_sha = _git(fwork, "rev-parse", "HEAD")
            _git(fwork, "push", "origin", "feat/fork-e2e")

        st, mr_data = _http(
            f"{url}/api/v4/projects/{fk_proj['id']}/merge_requests",
            method="POST",
            headers={"PRIVATE-TOKEN": contrib_tok},
            data={
                "source_branch": "feat/fork-e2e",
                "target_branch": "main",
                "target_project_id": up_proj["id"],
                "title": "feat: fork mr change",
            },
        )
        assert st == 201, mr_data

        deadline = time.monotonic() + 180
        run_found = None
        while time.monotonic() < deadline:
            runs = upstream.checks.runs(head_sha=head_sha) or fork.checks.runs(
                head_sha=head_sha
            )
            if runs:
                run_found = runs[0]
                if run_found.status == "completed":
                    break
            time.sleep(2)
        assert run_found is not None and run_found.conclusion == "success", run_found
    finally:
        contrib.delete_repo(contrib_user, repo_name)
        admin.delete_repo(admin_user, repo_name)
