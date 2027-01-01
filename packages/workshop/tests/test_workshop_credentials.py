"""Tests for [forge.identity.*], org role, GitHub App lookup, and fm credential.*."""

from __future__ import annotations

import functools
import io
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from livery import git
from livery.footman import Failed
from livery.forge import EnvironmentConfig, ForgeError, GithubForge, RepoConfig
from livery.forge.testing import FakeForge
from livery.workshop._ci_generate import generate
from livery.workshop._credentials import (
    all_credentials,
    credential_statuses,
    setup_credential,
)
from livery.workshop._forge_lane import admin_forge, org_forge, org_owner, this_forge
from livery.workshop._security import (
    format_tier_summary,
    live_security_findings,
    offline_security_findings,
)
from livery.workshop._tokens import (
    admin_token,
    clear_app_auth_cache,
    identity_config,
    org_token,
    resolve_role_token,
)


@functools.lru_cache(maxsize=1)
def _sample_rsa_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


class _StubResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self._data = json.dumps(body).encode("utf-8")
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _StubResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _StubOpener:
    def __init__(
        self, routes: dict[tuple[str, str], tuple[int, dict[str, Any]]]
    ) -> None:
        self._routes = routes

    def open(self, request: urllib.request.Request, timeout: float = 30.0) -> Any:
        del timeout
        method = request.get_method()
        url = request.full_url
        for (m, suffix), (status, payload) in self._routes.items():
            if method == m and url.endswith(suffix):
                return _StubResponse(status, payload)
        raise urllib.error.HTTPError(
            url,
            404,
            "not found",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"message":"Not Found"}'),
        )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_app_auth_cache()
    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "GITLAB_CI",
        "GITEA_ACTIONS",
        "FORGE_TOKEN",
        "FORGE_TOKEN__GITHUB_COM",
        "FORGE_ADMIN_TOKEN",
        "FORGE_ADMIN_TOKEN__GITHUB_COM",
        "FORGE_ORG_TOKEN",
        "FORGE_ORG_TOKEN__GITHUB_COM",
        "FORGE_APP_KEY",
        "FORGE_ADMIN_APP_KEY",
        "FORGE_ORG_APP_KEY",
        "GITHUB_TOKEN",
        "PYPI_TOKEN",
        "UV_PUBLISH_TOKEN",
        "CUSTOM_ADMIN_SECRET",
        "CUSTOM_AUTO_SECRET",
    ):
        monkeypatch.delenv(var, raising=False)


def _workspace(tmp_path: Path, toml_text: str) -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True)
    (root / "workshop.toml").write_text(toml_text, encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    return root


def test_the_admin_lookup_does_not_fall_back_to_the_everyday_token_in_ci(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORGE_TOKEN", "everyday")
    assert admin_token("github", "", ci=False) == ("everyday", "FORGE_TOKEN")
    assert admin_token("github", "", ci=True) == ("", "")
    monkeypatch.setenv("CI", "true")
    assert admin_token("github", "") == ("", "")
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "ci-admin")
    assert admin_token("github", "") == ("ci-admin", "FORGE_ADMIN_TOKEN")


def test_the_org_role_at_the_desk_falls_back_to_the_everyday_token_not_the_admin_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "admin-only")
    assert org_token("github", "", ci=False) == ("", "")
    monkeypatch.setenv("FORGE_TOKEN", "everyday")
    assert org_token("github", "", ci=False) == ("everyday", "FORGE_TOKEN")
    monkeypatch.setenv("FORGE_ORG_TOKEN", "org-secret")
    assert org_token("github", "", ci=False) == ("org-secret", "FORGE_ORG_TOKEN")


def test_the_org_role_in_ci_never_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORGE_TOKEN", "everyday")
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "admin-only")
    assert org_token("github", "", ci=True) == ("", "")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert org_token("github", "") == ("", "")


def test_a_secret_name_the_forge_refuses_is_refused_naming_the_rule() -> None:
    contract = {
        "forge": {
            "kind": "github",
            "owner": "acme",
            "identity": {
                "automation": {"secret": "GITHUB_CUSTOM_TOKEN"},
            },
        }
    }
    with pytest.raises(Failed, match="GITHUB_"):
        identity_config(contract, "automation")


def test_app_source_validation_refuses_non_github_and_missing_app_id() -> None:
    with pytest.raises(Failed, match="only supported on GitHub"):
        identity_config(
            {
                "forge": {
                    "kind": "gitlab",
                    "owner": "acme",
                    "identity": {"automation": {"source": "app", "app-id": 123}},
                }
            },
            "automation",
        )
    with pytest.raises(Failed, match="positive integer app-id"):
        identity_config(
            {
                "forge": {
                    "kind": "github",
                    "owner": "acme",
                    "identity": {"admin": {"source": "app"}},
                }
            },
            "admin",
        )


def test_resolve_role_token_mints_github_app_and_respects_custom_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pem = _sample_rsa_pem()
    root = _workspace(
        tmp_path,
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[forge.identity.automation]\nsource = "app"\napp-id = 42\n\n'
        '[forge.identity.admin]\nsecret = "CUSTOM_ADMIN_SECRET"\n\n'
        '[forge.identity.org]\nowner = "acme-examples"\n',
    )
    opener = _StubOpener(
        {
            ("GET", "/repos/acme/demo/installation"): (200, {"id": 900}),
            ("POST", "/app/installations/900/access_tokens"): (
                201,
                {"token": "ghs_minted_auto", "expires_at": "2099-01-01T00:00:00Z"},
            ),
        }
    )
    monkeypatch.delenv("FORGE_APP_KEY__GITHUB_COM", raising=False)
    monkeypatch.setenv("FORGE_APP_KEY", pem)
    assert resolve_role_token(root, "automation", repo="demo", opener=opener) == (
        "ghs_minted_auto",
        "FORGE_APP_KEY",
    )

    # Custom admin secret name resolves first.
    monkeypatch.setenv("CUSTOM_ADMIN_SECRET", "custom-adm")
    assert resolve_role_token(root, "admin") == ("custom-adm", "CUSTOM_ADMIN_SECRET")

    # Org owner reads [forge.identity.org] owner.
    assert org_owner(root) == "acme-examples"
    monkeypatch.setenv("FORGE_ORG_TOKEN", "org-tok")
    forge, var = org_forge(root)
    assert forge.token == "org-tok"
    assert var == "FORGE_ORG_TOKEN"

    # CI mode refuses missing org / admin credentials.
    monkeypatch.delenv("FORGE_ORG_TOKEN")
    monkeypatch.delenv("CUSTOM_ADMIN_SECRET")
    monkeypatch.setenv("CI", "true")
    with pytest.raises(Failed, match="missing org credential"):
        org_forge(root)
    with pytest.raises(Failed, match="missing admin credential"):
        admin_forge(root)


def test_workflows_and_security_reflect_forge_identity_tables(tmp_path: Path) -> None:
    root = _workspace(
        tmp_path,
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[forge.identity.automation]\nsource = "app"\napp-id = 101\n\n'
        '[forge.identity.admin]\nsecret = "CUSTOM_ADMIN_SECRET"\n\n'
        '[forge.identity.org]\nowner = "acme-fleet"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 1\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n',
    )
    files = generate(root)
    gov_doc = yaml.safe_load(files[".github/workflows/govern.yml"])
    govern_step = next(
        s
        for s in gov_doc["jobs"]["govern"]["steps"]
        if s.get("name") == "Govern repository settings"
    )
    assert (
        govern_step["env"]["FORGE_ADMIN_TOKEN"] == "${{ secrets.CUSTOM_ADMIN_SECRET }}"
    )

    maint_doc = yaml.safe_load(files[".github/workflows/maintenance.yml"])
    maint_step = next(
        s
        for s in maint_doc["jobs"]["maintenance"]["steps"]
        if s.get("name") == "Maintenance"
    )
    assert maint_step["env"]["FORGE_APP_KEY"] == "${{ secrets.FORGE_APP_KEY }}"

    tiers = format_tier_summary(root)
    assert "CUSTOM_ADMIN_SECRET" in tiers
    assert "FORGE_APP_KEY (GitHub App #101" in tiers
    assert "FORGE_ORG_TOKEN" in tiers

    # Invalid [forge.identity.*] fails offline security.check.
    bad_root = _workspace(
        tmp_path / "bad",
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "gitlab"\nowner = "acme"\n\n'
        '[forge.identity.admin]\nsource = "app"\napp-id = 5\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 1\n',
    )
    bad_findings = offline_security_findings(bad_root)
    assert any(
        f.what == "security: identities" and "only supported on GitHub" in f.found
        for f in bad_findings
    )

    # GitLab live check catches unprotected custom identity secret.
    gl_root = _workspace(
        tmp_path / "gl",
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "gitlab"\nowner = "acme"\n\n'
        '[forge.identity.admin]\nsecret = "CUSTOM_ADMIN_SECRET"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 1\n',
    )
    fake = FakeForge()
    fake.create_repo("acme", "demo", private=False, description="demo")
    repo = fake.repository("acme", "demo")
    repo.configure(RepoConfig(secrets={"CUSTOM_ADMIN_SECRET": "plain"}))
    live = live_security_findings(gl_root, fake, repo)
    assert any("CUSTOM_ADMIN_SECRET is unprotected" in f.found for f in live)


def test_credential_status_and_setup_across_core_and_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from workshop_installed import ensure_example_registries

    ensure_example_registries("conan")
    root = _workspace(
        tmp_path,
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[forge.identity.automation]\nsource = "app"\napp-id = 77\n\n'
        '[[registries.conan]]\nurl = "https://conan.example"\n'
        'token-env = "CONAN_TOK"\n',
    )
    creds = {c.name: c for c in all_credentials(root)}
    assert {"automation", "admin", "org", "registry-conan"} <= set(creds)
    assert creds["automation"].source == "app"
    assert creds["automation"].secret == "FORGE_APP_KEY"

    # Dry-run / non-interactive prints command and stores nothing.
    msg = setup_credential(root, "admin", dry_run=True)
    assert "no changes made" in msg
    out = capsys.readouterr().out
    assert "credential.setup admin --from-env" in out
    assert "Variables: Read and write" in out
    assert "actions_variables" in out

    # Unknown credential refuses listing known names.
    with pytest.raises(Failed, match="unknown credential 'nope'"):
        setup_credential(root, "nope")

    # Invalid PEM for source="app" refuses and stores nothing.
    fake = FakeForge()
    fake.create_repo("acme", "demo", private=False, description="demo")
    repo = fake.repository("acme", "demo")
    with pytest.raises(Failed, match="invalid GitHub App private key PEM"):
        setup_credential(root, "automation", value="not-a-pem", forge=fake, repo=repo)
    assert repo.secret_names(environment="automation") == ()

    # Valid PEM stores in protected environment without leaking the PEM.
    pem = _sample_rsa_pem()
    summary = setup_credential(root, "automation", value=pem, forge=fake, repo=repo)
    assert "FORGE_APP_KEY" in summary
    assert pem not in summary
    assert any(
        s.name == "FORGE_APP_KEY" for s in repo.secret_names(environment="automation")
    )

    # Live status reflects stored CI secrets.
    repo.configure(
        RepoConfig(
            environments=(EnvironmentConfig("govern", protected_branches_only=True),),
            environment_secrets={"govern": {"FORGE_ADMIN_TOKEN": "adm"}},
        )
    )
    statuses = {
        s.credential.name: s
        for s in credential_statuses(root, live=True, forge=fake, repo=repo)
    }
    assert statuses["automation"].ci_present is True
    assert statuses["admin"].ci_present is True

    # --scope=desk writes host-qualified name to shared env without printing value.
    shared_dir = tmp_path / "shared"
    monkeypatch.setattr("livery.workshop._env_tasks._shared_dir", lambda: shared_dir)
    desk_msg = setup_credential(root, "admin", value="desk-admin-secret", scope="desk")
    assert "FORGE_ADMIN_TOKEN__GITHUB_COM" in desk_msg
    assert "desk-admin-secret" not in desk_msg
    assert "FORGE_ADMIN_TOKEN__GITHUB_COM=desk-admin-secret" in (
        shared_dir / ".repo.shared.env"
    ).read_text("utf-8")

    # this_forge honors custom automation secret when set.
    plain_root = _workspace(
        tmp_path / "plain",
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[forge.identity.automation]\nsecret = "CUSTOM_AUTO_SECRET"\n',
    )
    monkeypatch.setenv("CUSTOM_AUTO_SECRET", "auto-tok")
    assert this_forge(plain_root).token == "auto-tok"


def test_github_app_manifest_loopback_flow_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import html as html_lib
    import re
    import threading
    from urllib.parse import parse_qs, urlsplit

    from workshop_installed import ensure_example_registries

    # A bind that asks the resolver for a name can block for 35 seconds.
    monkeypatch.setattr(
        "socket.getfqdn", lambda name="": pytest.fail(f"looked up {name!r}")
    )
    ensure_example_registries("conan")
    pem = _sample_rsa_pem()
    root = _workspace(
        tmp_path / "manifest-ws",
        '[workspace]\nname = "acme-demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n',
    )
    fake = FakeForge()
    fake.create_repo("acme", "acme-demo", private=True, description="demo")
    repo = fake.repository("acme", "acme-demo")

    opener = _StubOpener(
        {
            ("POST", "/app-manifests/gh-code-123/conversions"): (
                201,
                {
                    "id": 98765,
                    "slug": "acme-demo-automation",
                    "name": "acme-demo-automation",
                    "pem": pem,
                    "html_url": "https://github.com/apps/acme-demo-automation",
                    "owner": {"login": "acme"},
                    "client_id": "Iv1.test",
                },
            ),
        }
    )

    observed: dict[str, Any] = {}
    workers: list[threading.Thread] = []
    worker_errors: list[BaseException] = []

    def _drive_browser(start_url: str) -> None:
        def _worker() -> None:
            try:
                # 1. GET /start returns self-submitting form with org URL & CSRF state.
                with urllib.request.urlopen(start_url, timeout=10) as resp:
                    observed["start_status"] = resp.status
                    body = resp.read().decode("utf-8")
                action_match = re.search(r'action="([^"]+)"', body)
                assert action_match is not None
                action_url = html_lib.unescape(action_match.group(1))
                observed["action_url"] = action_url
                state = parse_qs(urlsplit(action_url).query)["state"][0]
                manifest_match = re.search(r'name="manifest" value="([^"]+)"', body)
                assert manifest_match is not None
                observed["manifest"] = json.loads(
                    html_lib.unescape(manifest_match.group(1))
                )

                base = start_url.rsplit("/start", 1)[0]

                # 2. Bad state on /callback is rejected with HTTP 400 (CSRF protection).
                try:
                    urllib.request.urlopen(
                        f"{base}/callback?code=gh-code-123&state=forged-state",
                        timeout=10,
                    )
                except urllib.error.HTTPError as exc:
                    observed["bad_state_status"] = exc.code
                else:
                    observed["bad_state_status"] = 200

                # 3. Missing code on /callback is rejected with HTTP 400.
                try:
                    urllib.request.urlopen(f"{base}/callback?state={state}", timeout=10)
                except urllib.error.HTTPError as exc:
                    observed["missing_code_status"] = exc.code
                else:
                    observed["missing_code_status"] = 200

                # 4. Valid code + state completes exchange and shuts server down.
                with urllib.request.urlopen(
                    f"{base}/callback?code=gh-code-123&state={state}", timeout=10
                ) as cb_resp:
                    observed["callback_status"] = cb_resp.status
                    observed["callback_body"] = cb_resp.read().decode("utf-8")
            except BaseException as exc:
                worker_errors.append(exc)

        thread = threading.Thread(target=_worker, daemon=True)
        workers.append(thread)
        thread.start()

    opened_urls: list[str] = []
    summary = setup_credential(
        root,
        "automation",
        manifest=True,
        forge=fake,
        repo=repo,
        opener=opener,
        open_browser=opened_urls.append,
        on_server_ready=_drive_browser,
    )
    for worker in workers:
        worker.join(timeout=10.0)
        assert not worker.is_alive()
    if worker_errors:
        raise worker_errors[0]
    out = capsys.readouterr().out

    assert observed["start_status"] == 200
    assert observed["action_url"].startswith(
        "https://github.com/organizations/acme/settings/apps/new?state="
    )
    assert observed["manifest"]["default_permissions"]["actions"] == "write"
    assert observed["manifest"]["default_permissions"]["checks"] == "read"
    assert observed["manifest"]["default_permissions"]["statuses"] == "read"
    assert observed["bad_state_status"] == 400
    assert observed["missing_code_status"] == 400
    assert observed["callback_status"] == 200
    assert "98765" in observed["callback_body"]
    assert pem not in observed["callback_body"]
    assert len(opened_urls) == 1
    assert "98765" in summary
    assert pem not in summary
    assert pem not in out
    assert "https://github.com/apps/acme-demo-automation/installations/new" in out
    assert "[forge.identity.automation]" in out
    assert "app-id = 98765" in out
    assert any(
        s.name == "FORGE_APP_KEY" for s in repo.secret_names(environment="automation")
    )


def test_github_app_manifest_output_dir_dry_run_personal_and_refusals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import html as html_lib
    import os
    import re
    import stat
    import threading
    from urllib.parse import parse_qs, urlsplit

    from workshop_installed import ensure_example_registries

    ensure_example_registries("conan")
    pem = _sample_rsa_pem()
    root = _workspace(
        tmp_path / "manifest-opts",
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[[registries.conan]]\nurl = "https://conan.example"\n'
        'token-env = "CONAN_TOK"\n',
    )

    # Dry-run prints preview and changes nothing.
    dry = setup_credential(root, "admin", manifest=True, personal=True, dry_run=True)
    dry_out = capsys.readouterr().out
    assert "dry-run complete" in dry
    assert "https://github.com/settings/apps/new" in dry_out
    assert "FORGE_ADMIN_APP_KEY" in dry_out
    assert "administration:write" in dry_out

    # Refusals: --org + --personal together, non-role credential, non-GitHub forge.
    with pytest.raises(Failed, match="either --org or --personal"):
        setup_credential(
            root, "automation", manifest=True, org="acme", personal=True, dry_run=True
        )
    with pytest.raises(Failed, match="only supported for forge identity roles"):
        setup_credential(root, "registry-conan", manifest=True, dry_run=True)
    gl_root = _workspace(
        tmp_path / "manifest-gl",
        '[workspace]\nextensions = []\n\n[forge]\nkind = "gitlab"\nowner = "acme"\n',
    )
    with pytest.raises(Failed, match="only supported on GitHub"):
        setup_credential(gl_root, "automation", manifest=True, dry_run=True)

    # --output-dir writes 0600 PEM + JSON metadata without touching forge secrets.
    out_dir = tmp_path / "exported-app"
    opener = _StubOpener(
        {
            ("POST", "/app-manifests/admin-code/conversions"): (
                201,
                {
                    "id": 555,
                    "slug": "demo-admin",
                    "name": "demo-admin",
                    "pem": pem,
                    "html_url": "https://github.com/apps/demo-admin",
                    "owner": {"login": "alice"},
                    "client_id": "Iv1.adm",
                },
            ),
        }
    )

    personal_workers: list[threading.Thread] = []
    personal_errors: list[BaseException] = []

    def _drive_personal(start_url: str) -> None:
        def _worker() -> None:
            try:
                with urllib.request.urlopen(start_url, timeout=10) as resp:
                    body = resp.read().decode("utf-8")
                action_match = re.search(r'action="([^"]+)"', body)
                assert action_match is not None
                action_url = html_lib.unescape(action_match.group(1))
                assert action_url.startswith(
                    "https://github.com/settings/apps/new?state="
                )
                state = parse_qs(urlsplit(action_url).query)["state"][0]
                base = start_url.rsplit("/start", 1)[0]
                with urllib.request.urlopen(
                    f"{base}/callback?code=admin-code&state={state}", timeout=10
                ) as cb_resp:
                    assert cb_resp.status == 200
            except BaseException as exc:
                personal_errors.append(exc)

        thread = threading.Thread(target=_worker, daemon=True)
        personal_workers.append(thread)
        thread.start()

    summary = setup_credential(
        root,
        "admin",
        manifest=True,
        personal=True,
        no_browser=True,
        output_dir=str(out_dir),
        opener=opener,
        on_server_ready=_drive_personal,
    )
    for worker in personal_workers:
        worker.join(timeout=10.0)
        assert not worker.is_alive()
    if personal_errors:
        raise personal_errors[0]
    out = capsys.readouterr().out
    assert pem not in out and pem not in summary
    pem_file = out_dir / "demo-admin.private-key.pem"
    meta_file = out_dir / "demo-admin.app.json"
    assert pem_file.read_text("utf-8") == pem
    if os.name != "nt":
        assert stat.S_IMODE(pem_file.stat().st_mode) == 0o600
    meta = json.loads(meta_file.read_text("utf-8"))
    assert meta["app_id"] == 555
    assert meta["secret"] == "FORGE_ADMIN_APP_KEY"
    assert "pem" not in meta


def test_non_python_registry_routes_token_into_publish_env_and_omits_pypi_token(
    tmp_path: Path,
) -> None:
    """Non-Python registry token-env routes into publish and omits PYPI_TOKEN."""
    import yaml

    from livery.workshop._ci_generate import generate
    from workshop_installed import ensure_example_registries

    ensure_example_registries("conan")
    root = _workspace(
        tmp_path / "cpp-only",
        '[workspace]\nextensions = ["conan"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n\n'
        '[[registries.conan]]\nurl = "https://conan.example"\n'
        'token-env = "CONAN_PUBLISH_TOKEN"\n',
    )
    pkg = root / "packages" / "native-lib"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text('name = "acme-native-lib"\n', encoding="utf-8")
    (pkg / "conanfile.py").write_text(
        "from conan import ConanFile\n"
        'class NativeLib(ConanFile):\n    name = "acme-native-lib"\n',
        encoding="utf-8",
    )

    creds = {c.name: c for c in all_credentials(root)}
    assert creds["registry-conan"].secret == "CONAN_PUBLISH_TOKEN"
    assert creds["registry-conan"].environment == "publish"

    release_doc = yaml.safe_load(generate(root)[".github/workflows/release.yml"])
    publish_job = release_doc["jobs"]["publish"]
    assert publish_job["environment"] == "publish"
    assert "id-token" not in publish_job.get("permissions", {})
    publish_step = next(
        s for s in publish_job["steps"] if s.get("name") == "Publish the wave"
    )
    step_env = publish_step["env"]
    assert step_env["CONAN_PUBLISH_TOKEN"] == "${{ secrets.CONAN_PUBLISH_TOKEN }}"
    assert step_env["FORGE_TOKEN"] == "${{ github.token }}"
    assert "UV_PUBLISH_TOKEN" not in step_env
    assert "PYPI_TOKEN" not in str(step_env)
    assert "secrets.FORGE_TOKEN" not in str(publish_job)


def test_credential_setup_desk_host_qualifies_and_handles_multiline_app_pem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--scope=desk host-qualifies forge creds and handles multi-line App PEMs."""
    import io
    import os
    import stat

    from livery.workshop._tokens import clear_app_auth_cache, resolve_role_token

    pem = _sample_rsa_pem()
    shared_dir = tmp_path / "shared"
    monkeypatch.setattr("livery.workshop._env_tasks._shared_dir", lambda: shared_dir)

    # 1. Two hosts differing only by '-' vs '.' get distinct desk keys.
    dash_root = _workspace(
        tmp_path / "dash",
        "[workspace]\nextensions = []\n"
        '[forge]\nkind = "gitea"\nowner = "acme"\nurl = "https://git.a-b.com"\n',
    )
    dot_root = _workspace(
        tmp_path / "dot",
        "[workspace]\nextensions = []\n"
        '[forge]\nkind = "gitea"\nowner = "acme"\nurl = "https://git.a.b.com"\n',
    )
    setup_credential(dash_root, "admin", value="tok-dash", scope="desk")
    setup_credential(dot_root, "admin", value="tok-dot", scope="desk")
    shared_env = shared_dir / ".repo.shared.env"
    env_text = shared_env.read_text("utf-8")
    assert "FORGE_ADMIN_TOKEN__GIT_A__HB_COM=tok-dash" in env_text
    assert "FORGE_ADMIN_TOKEN__GIT_A_B_COM=tok-dot" in env_text
    if os.name != "nt":
        assert stat.S_IMODE(shared_env.stat().st_mode) == 0o600

    # 2. App PEM via --key-file and --scope=desk writes 0600 file + path in shared env.
    gh_root = _workspace(
        tmp_path / "gh-app",
        "[workspace]\nextensions = []\n"
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[forge.identity.automation]\nsource = "app"\napp-id = 42\n',
    )
    src_pem = tmp_path / "input.pem"
    src_pem.write_text(pem, encoding="utf-8")
    summary = setup_credential(
        gh_root, "automation", key_file=str(src_pem), scope="desk"
    )
    assert "FORGE_APP_KEY__GITHUB_COM" in summary
    assert pem not in summary
    stored_pem = shared_dir / "keys" / "FORGE_APP_KEY__GITHUB_COM.pem"
    assert stored_pem.is_file()
    assert stored_pem.read_text("utf-8") == pem
    if os.name != "nt":
        assert stat.S_IMODE(stored_pem.stat().st_mode) == 0o600
    assert f"FORGE_APP_KEY__GITHUB_COM={stored_pem}" in shared_env.read_text("utf-8")

    # resolve_role_token reads the stored PEM file path transparently to mint a token.
    clear_app_auth_cache()
    monkeypatch.setenv("FORGE_APP_KEY__GITHUB_COM", str(stored_pem))
    opener = _StubOpener(
        {
            ("GET", "/repos/acme/demo/installation"): (200, {"id": 900}),
            ("POST", "/app/installations/900/access_tokens"): (
                201,
                {"token": "ghs_from_desk_pem", "expires_at": "2099-01-01T00:00:00Z"},
            ),
        }
    )
    minted_token, armed_var = resolve_role_token(
        gh_root, "automation", repo="demo", opener=opener
    )
    assert minted_token == "ghs_from_desk_pem"
    assert armed_var == "FORGE_APP_KEY__GITHUB_COM"

    # 3. Interactive App PEM reads full multi-line PEM from stdin (never getpass).
    fake = FakeForge()
    fake.create_repo("acme", "demo", private=True, description="demo")
    repo = fake.repository("acme", "demo")
    monkeypatch.setattr("sys.stdin", io.StringIO(pem))
    monkeypatch.setattr(
        "getpass.getpass",
        lambda _p="": (_ for _ in ()).throw(AssertionError("must not call getpass")),
    )
    stdin_summary = setup_credential(
        gh_root, "automation", interactive=True, forge=fake, repo=repo
    )
    assert "FORGE_APP_KEY" in stdin_summary
    assert any(
        s.name == "FORGE_APP_KEY" for s in repo.secret_names(environment="automation")
    )

    # 4. Missing --key-file refuses cleanly.
    with pytest.raises(Failed, match="does not exist"):
        setup_credential(
            gh_root, "automation", key_file=str(tmp_path / "missing.pem"), scope="desk"
        )

    # 5. --manifest --scope=desk stores the created App PEM as 0600 file + path.
    import html as html_lib
    import re
    import threading
    from urllib.parse import parse_qs, urlsplit

    manifest_opener = _StubOpener(
        {
            ("POST", "/app-manifests/desk-code/conversions"): (
                201,
                {
                    "id": 777,
                    "slug": "acme-desk-app",
                    "name": "acme-desk-app",
                    "pem": pem,
                    "html_url": "https://github.com/apps/acme-desk-app",
                    "owner": {"login": "acme"},
                    "client_id": "Iv1.desk",
                },
            ),
        }
    )

    def _drive_desk(start_url: str) -> None:
        def _worker() -> None:
            with urllib.request.urlopen(start_url, timeout=10) as resp:
                body = resp.read().decode("utf-8")
            m = re.search(r'action="([^"]+)"', body)
            assert m is not None
            state = parse_qs(urlsplit(html_lib.unescape(m.group(1))).query)["state"][0]
            base = start_url.rsplit("/start", 1)[0]
            with urllib.request.urlopen(
                f"{base}/callback?code=desk-code&state={state}", timeout=10
            ):
                pass

        threading.Thread(target=_worker, daemon=True).start()

    desk_manifest_summary = setup_credential(
        gh_root,
        "admin",
        manifest=True,
        scope="desk",
        no_browser=True,
        opener=manifest_opener,
        on_server_ready=_drive_desk,
    )
    assert "777" in desk_manifest_summary
    assert "FORGE_ADMIN_APP_KEY__GITHUB_COM" in desk_manifest_summary
    assert pem not in desk_manifest_summary
    admin_pem_file = shared_dir / "keys" / "FORGE_ADMIN_APP_KEY__GITHUB_COM.pem"
    assert admin_pem_file.read_text("utf-8") == pem
    if os.name != "nt":
        assert stat.S_IMODE(admin_pem_file.stat().st_mode) == 0o600
    assert f"FORGE_ADMIN_APP_KEY__GITHUB_COM={admin_pem_file}" in shared_env.read_text(
        "utf-8"
    )

    # 6. connect_role_github_app supplies bot_login (<app_slug>[bot]) without GET /user,
    #    and place_secret falls back to `gh auth token` on 403 PAT errors at the desk.
    from livery.workshop._governance import place_secret
    from livery.workshop._tokens import clear_app_auth_cache, connect_role_github_app

    clear_app_auth_cache()
    (gh_root / "workshop.toml").write_text(
        '[workspace]\nname = "acme-demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[forge.identity.automation]\nsource = "app"\napp-id = 6321039\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("FORGE_APP_KEY__GITHUB_COM", raising=False)
    monkeypatch.setenv("FORGE_APP_KEY", pem)
    app_opener = _StubOpener(
        {
            ("GET", "/repos/acme/acme-demo/installation"): (
                200,
                {"id": 910, "app_slug": "liveryhq"},
            ),
            ("POST", "/app/installations/910/access_tokens"): (
                201,
                {"token": "ghs_live_auto", "expires_at": "2099-01-01T00:00:00Z"},
            ),
            ("GET", "/user"): (
                403,
                {"message": "Resource not accessible by integration"},
            ),
        }
    )
    connected_app, app_var = connect_role_github_app(
        gh_root, "automation", repo="acme-demo", opener=app_opener
    )
    assert connected_app is not None
    assert app_var == "FORGE_APP_KEY"
    assert connected_app.whoami() == "liveryhq[bot]"
    clear_app_auth_cache()

    # place_secret desk fallback when FORGE_ADMIN_TOKEN gets 403 PAT error.
    git.run(gh_root, "init")
    git.run(gh_root, "remote", "add", "origin", "https://github.com/acme/acme-demo.git")

    class _Pat403Repo:
        def configure(self, _cfg: Any) -> None:
            raise ForgeError(
                "HTTP 403 on PUT /repos/acme/acme-demo/environments/automation:"
                ' {"message":"Resource not accessible by personal access token"}',
                status=403,
            )

    configured_via_cli: list[Any] = []

    class _CliRepo:
        def configure(self, cfg: Any) -> None:
            configured_via_cli.append(cfg)

    class _CliForge:
        token = "gho_cli_full_repo_token"

        def repository(self, _o: str, _n: str) -> _CliRepo:
            return _CliRepo()

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _r: (_Pat403Repo(), "FORGE_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_forge",
        lambda _r: (
            type(
                "_AdminF",
                (),
                {"token": "github_pat_fine", "supports": lambda self, _c: True},
            )(),
            "FORGE_ADMIN_TOKEN",
        ),
    )
    monkeypatch.setattr(GithubForge, "connect", lambda **_kw: _CliForge())
    placed = place_secret(gh_root, "FORGE_APP_KEY", pem, environment="automation")
    assert "stored in protected environment 'automation'" in placed
    assert len(configured_via_cli) == 1

    # 7. configure_ci_git_push_token replaces actions/checkout cred file in place in CI.
    import base64

    from livery.workshop._tokens import configure_ci_git_push_token

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    cred_file = tmp_path / "git-credentials-checkout.config"
    cred_file.write_text(
        '[http "https://github.com/"]\n\textraheader = AUTHORIZATION: basic old\n',
        encoding="utf-8",
    )
    git_dir = Path(git.run(gh_root, "rev-parse", "--absolute-git-dir").strip())
    git.run(
        gh_root,
        "config",
        "--local",
        f"includeIf.gitdir:{git_dir.as_posix()}.path",
        cred_file.as_posix(),
    )
    configure_ci_git_push_token(gh_root, "ghs_minted_bot_token")
    expected_b64 = base64.b64encode(b"x-access-token:ghs_minted_bot_token").decode(
        "ascii"
    )
    updated_cred = cred_file.read_text("utf-8")
    assert f"AUTHORIZATION: basic {expected_b64}" in updated_cred
    assert "AUTHORIZATION: basic old" not in updated_cred

    # Fallback when no includeIf cred file exists yet: writes 0600 file in RUNNER_TEMP.
    fresh_repo = tmp_path / "fresh-ci-repo"
    fresh_repo.mkdir()
    git.run(fresh_repo, "init")
    git.run(
        fresh_repo, "remote", "add", "origin", "https://github.com/acme/fresh-demo.git"
    )
    runner_tmp = tmp_path / "runner_temp"
    monkeypatch.setenv("RUNNER_TEMP", str(runner_tmp))
    configure_ci_git_push_token(fresh_repo, "ghs_fresh_token")
    expected_fresh = base64.b64encode(b"x-access-token:ghs_fresh_token").decode("ascii")
    created_files = list(runner_tmp.glob("livery-git-credentials-*.config"))
    assert len(created_files) == 1
    assert f"AUTHORIZATION: basic {expected_fresh}" in created_files[0].read_text(
        "utf-8"
    )
