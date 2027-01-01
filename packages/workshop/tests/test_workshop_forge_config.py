"""Forge/org ``workshop-config`` resolution, pinning, provenance, and CI deploy."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.forge.testing import FakeForge
from livery.workshop._ci_generate import (
    _job_enabled,
    disabled_deploy_jobs,
)
from livery.workshop._contract import (
    forget_contracts,
    load_contract,
    load_contract_unjudged,
)
from livery.workshop._doctor import forge_findings
from livery.workshop._env_tasks import env_show
from livery.workshop._forge_config import (
    CACHE_DIR_ENV,
    CONFIG_FILE,
    active_forge_config,
    candidate_targets,
    parse_remote_url,
    refresh_forge_config,
    repo_cache_dir,
)
from livery.workshop._fragment_engine import (
    read_forge_config_pin,
    write_forge_config_pin,
)
from livery.workshop._triggers import Job


def _init_repo(
    path: Path,
    *,
    origin: str = "",
    upstream: str = "",
    contract: str = '[workspace]\nname = "demo"\nextensions = ["python"]\n',
) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(path)], check=True
    )
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "t@example.invalid"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "commit.gpgsign", "false"], check=True
    )
    if origin:
        subprocess.run(
            ["git", "-C", str(path), "remote", "add", "origin", origin], check=True
        )
    if upstream:
        subprocess.run(
            ["git", "-C", str(path), "remote", "add", "upstream", upstream], check=True
        )
    (path / "workshop.toml").write_text(contract, encoding="utf-8")
    return path


def _seed_cache_git(
    cache_root: Path,
    qualifier: str,
    owner: str,
    config_toml: str,
) -> tuple[Path, str]:
    repo_dir = cache_root.joinpath(qualifier, *owner.split("/"), "workshop-config")
    repo_dir.mkdir(parents=True, exist_ok=True)
    if not (repo_dir / ".git").exists():
        subprocess.run(
            ["git", "init", "-q", "--initial-branch=main", str(repo_dir)], check=True
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", "user.email", "t@example.invalid"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", "commit.gpgsign", "false"],
            check=True,
        )
    (repo_dir / CONFIG_FILE).write_text(config_toml, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", CONFIG_FILE], check=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-qm", "chore: config"], check=True
    )
    sha = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return repo_dir, sha


@pytest.fixture(autouse=True)
def _clean_contract_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    forget_contracts()
    monkeypatch.setenv(CACHE_DIR_ENV, str(tmp_path / "wc-cache"))
    for var in (
        "GITHUB_SERVER_URL",
        "GITHUB_REPOSITORY",
        "GITHUB_WORKSPACE",
        "CI_SERVER_URL",
        "CI_PROJECT_PATH",
        "CI_PROJECT_DIR",
    ):
        monkeypatch.delenv(var, raising=False)


# --- Refusals first ----------------------------------------------------------


def test_workshop_config_unknown_key_refuses_naming_config_toml(
    tmp_path: Path,
) -> None:
    repo = _init_repo(
        tmp_path / "repo", origin="http://localhost:50001/livery/demo.git"
    )
    cache = tmp_path / "wc-cache"
    _seed_cache_git(
        cache,
        "LOCALHOST_50001",
        "livery",
        "[enforced.ci]\nnonesuch-key = true\n",
    )
    with pytest.raises(Failed, match=r"(?s)workshop-config/config\.toml.*nonesuch-key"):
        load_contract(repo / "workshop.toml")


def test_workshop_config_unknown_top_level_section_refuses(tmp_path: Path) -> None:
    repo = _init_repo(
        tmp_path / "repo", origin="http://localhost:50001/livery/demo.git"
    )
    cache = tmp_path / "wc-cache"
    _seed_cache_git(
        cache,
        "LOCALHOST_50001",
        "livery",
        '[forge]\nkind = "gitea"\n',
    )
    with pytest.raises(Failed, match=r"allows only \[defaults\] and \[enforced\]"):
        load_contract(repo / "workshop.toml")


# --- Precedence, optionality, forks, subgroups, unlisted extensions ----------


def test_missing_workshop_config_is_a_silent_noop(tmp_path: Path) -> None:
    repo = _init_repo(
        tmp_path / "repo",
        origin="https://github.com/solo-dev/toy.git",
        contract=(
            '[workspace]\nname = "toy"\nextensions = ["python"]\n'
            '[forge]\nkind = "github"\nowner = "solo-dev"\n'
        ),
    )
    loaded = load_contract(repo / "workshop.toml")
    assert loaded["forge"] == {"kind": "github", "owner": "solo-dev"}
    assert active_forge_config(repo) is None


def test_workshop_config_defaults_yield_to_repo_and_enforced_wins(
    tmp_path: Path,
) -> None:
    repo = _init_repo(
        tmp_path / "repo",
        origin="http://localhost:50002/livery/demo.git",
        contract=(
            '[workspace]\nname = "demo"\nextensions = ["python"]\n'
            '[forge]\nkind = "github"\nowner = "liveryhq"\n'
            '[forge.identity.automation]\nsource = "app"\napp-id = 42\n'
            '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n'
            'shards = { "ubuntu-latest" = 2 }\n'
            "automerge = true\n"
        ),
    )
    cache = tmp_path / "wc-cache"
    _seed_cache_git(
        cache,
        "LOCALHOST_50002",
        "livery",
        (
            "[defaults.ci]\n"
            "automerge = false\n"
            'required-context = "org-gate"\n'
            "[enforced.forge]\n"
            'kind = "gitea"\n'
            'owner = "livery"\n'
            'url = "http://localhost:50002"\n'
            "[enforced.ci]\n"
            'runners = ["smoke-macos-arm64-01"]\n'
            "shards = {}\n"
            "deploy = false\n"
        ),
    )
    loaded = load_contract(repo / "workshop.toml")
    # Default applied where repo omitted it; repo beat default where specified.
    assert loaded["ci"]["required-context"] == "org-gate"
    assert loaded["ci"]["automerge"] is True
    # Enforced won over repo and replaced [forge] whole (stripping GitHub App identity).
    assert loaded["forge"] == {
        "kind": "gitea",
        "owner": "livery",
        "url": "http://localhost:50002",
    }
    assert loaded["ci"]["runners"] == ["smoke-macos-arm64-01"]
    assert loaded["ci"]["shards"] == {}
    assert loaded["ci"]["deploy"] is False


def test_fork_origin_falls_back_to_upstream_workshop_config(tmp_path: Path) -> None:
    repo = _init_repo(
        tmp_path / "fork",
        origin="git@github.com:alice/livery.git",
        upstream="git@github.com:liveryhq/livery.git",
    )
    cache = tmp_path / "wc-cache"
    _seed_cache_git(
        cache,
        "GITHUB_COM",
        "liveryhq",
        '[defaults.ci]\nrequired-context = "upstream-gate"\n',
    )
    loaded = load_contract(repo / "workshop.toml")
    assert loaded["ci"]["required-context"] == "upstream-gate"


def test_nested_gitlab_subgroup_walks_upward_to_parent_workshop_config(
    tmp_path: Path,
) -> None:
    repo = _init_repo(
        tmp_path / "sub",
        origin="http://gitlab.local:8929/company/division/team/app.git",
    )
    cache = tmp_path / "wc-cache"
    _seed_cache_git(
        cache,
        "GITLAB_LOCAL_8929",
        "company",
        '[defaults.ci]\nrequired-context = "company-gate"\n',
    )
    loaded = load_contract(repo / "workshop.toml")
    assert loaded["ci"]["required-context"] == "company-gate"


def test_unlisted_extension_table_in_workshop_config_is_skipped_not_refused(
    tmp_path: Path,
) -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed("cloudflare")
    repo = _init_repo(
        tmp_path / "repo",
        origin="http://localhost:50003/livery/demo.git",
        contract='[workspace]\nname = "demo"\nextensions = ["python"]\n',
    )
    cache = tmp_path / "wc-cache"
    _seed_cache_git(
        cache,
        "LOCALHOST_50003",
        "livery",
        '[defaults.cloudflare]\naccount-id = "acct-123"\n'
        '[defaults.ci]\nrequired-context = "gate"\n',
    )
    loaded = load_contract(repo / "workshop.toml")
    assert "cloudflare" not in loaded
    assert loaded["ci"]["required-context"] == "gate"


def test_uninstalled_extension_table_in_workshop_config_is_skipped_not_refused(
    tmp_path: Path,
) -> None:
    """Tables for extensions not installed in this venv are dropped before judging."""
    repo = _init_repo(
        tmp_path / "repo",
        origin="http://localhost:50013/livery/demo.git",
        contract='[workspace]\nname = "demo"\nextensions = ["python"]\n',
    )
    cache = tmp_path / "wc-cache"
    _seed_cache_git(
        cache,
        "LOCALHOST_50013",
        "livery",
        '[defaults.uninstalled-ext]\naccount-id = "acct-123"\n'
        "[enforced.another-uninstalled-ext]\nenabled = false\n"
        '[defaults.ci]\nrequired-context = "gate"\n',
    )
    loaded = load_contract(repo / "workshop.toml")
    assert "uninstalled-ext" not in loaded
    assert "another-uninstalled-ext" not in loaded
    assert loaded["ci"]["required-context"] == "gate"


def test_non_table_top_level_key_in_workshop_config_still_refuses(
    tmp_path: Path,
) -> None:
    """A stray non-table scalar in [defaults] or [enforced] is still rejected."""
    repo = _init_repo(
        tmp_path / "repo",
        origin="http://localhost:50014/livery/demo.git",
        contract='[workspace]\nname = "demo"\nextensions = ["python"]\n',
    )
    cache = tmp_path / "wc-cache"
    _seed_cache_git(
        cache,
        "LOCALHOST_50014",
        "livery",
        "[defaults]\nstray-scalar = true\n",
    )
    with pytest.raises(Failed, match=r"(?s)workshop-config/config\.toml.*stray-scalar"):
        load_contract(repo / "workshop.toml")


# --- SHA pinning in .workshop-rendered ---------------------------------------


def test_pinned_workshop_config_sha_keeps_drift_check_deterministic(
    tmp_path: Path,
) -> None:
    repo = _init_repo(
        tmp_path / "repo",
        origin="http://localhost:50004/livery/demo.git",
    )
    cache = tmp_path / "wc-cache"
    _, sha1 = _seed_cache_git(
        cache,
        "LOCALHOST_50004",
        "livery",
        '[enforced.ci]\nrunners = ["v1-runner"]\n',
    )
    pin = refresh_forge_config(repo, offline=True)
    assert pin == {
        "forge": "http://localhost:50004",
        "owner": "livery",
        "sha": sha1,
    }
    assert read_forge_config_pin(repo) == pin

    # Update workshop-config on main to v2; pinned load must still read v1!
    _, sha2 = _seed_cache_git(
        cache,
        "LOCALHOST_50004",
        "livery",
        '[enforced.ci]\nrunners = ["v2-runner"]\n',
    )
    assert sha2 != sha1
    forget_contracts()
    pinned_loaded = load_contract(repo / "workshop.toml")
    assert pinned_loaded["ci"]["runners"] == ["v1-runner"]

    # live=True (used by govern) reads v2 immediately.
    live_loaded = load_contract(repo / "workshop.toml", live=True)
    assert live_loaded["ci"]["runners"] == ["v2-runner"]

    # Moving the checkout's remote to a different forge switches immediately!
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "set-url",
            "origin",
            "http://localhost:50005/livery/demo.git",
        ],
        check=True,
    )
    _seed_cache_git(
        cache,
        "LOCALHOST_50005",
        "livery",
        '[enforced.ci]\nrunners = ["other-forge-runner"]\n',
    )
    forget_contracts()
    switched = load_contract(repo / "workshop.toml")
    assert switched["ci"]["runners"] == ["other-forge-runner"]


# --- Provenance in fm env.show and fm doctor ---------------------------------


def test_env_show_and_doctor_name_active_workshop_config_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_repo(
        tmp_path / "repo",
        origin="http://localhost:50006/livery/demo.git",
        contract=(
            '[workspace]\nname = "demo"\nextensions = ["python"]\n'
            '[forge]\nkind = "github"\nowner = "liveryhq"\n'
        ),
    )
    cache = tmp_path / "wc-cache"
    _, sha = _seed_cache_git(
        cache,
        "LOCALHOST_50006",
        "livery",
        (
            "[enforced.forge]\n"
            'kind = "gitea"\n'
            'owner = "livery"\n'
            'url = "http://localhost:50006"\n'
            "[enforced.ci]\n"
            "deploy = false\n"
        ),
    )
    write_forge_config_pin(
        repo, {"forge": "http://localhost:50006", "owner": "livery", "sha": sha}
    )

    monkeypatch.setattr("livery.workshop._env_tasks._workspace", lambda: (repo, repo))
    monkeypatch.setattr("livery.workshop._env_tasks._shared_dir", lambda: tmp_path)
    env_show()
    out = capsys.readouterr().out
    assert "Workshop config: http://localhost:50006/livery/workshop-config" in out
    assert "forge.kind = 'gitea'  (enforced) (replaces committed 'github')" in out
    assert "ci.deploy = False  (enforced)" in out

    fake = FakeForge()
    findings = forge_findings(fake, repo)
    summaries = [f.what for f in findings]
    assert any(
        "workshop-config: http://localhost:50006/livery/workshop-config" in s
        for s in summaries
    )
    assert any("workshop-config enforced: forge.kind = 'gitea'" in s for s in summaries)


# --- Tier 1 isolated entry points honour workshop-config ---------------------


def test_isolated_govern_and_publish_honour_workshop_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._contract import unjudged
    from livery.workshop._registries import resolve_registries

    repo = _init_repo(
        tmp_path / "repo",
        origin="http://localhost:50007/livery/demo.git",
        contract=(
            '[workspace]\nname = "demo"\nextensions = ["python"]\n'
            '[forge]\nkind = "github"\nowner = "liveryhq"\n'
            '[[registries.python]]\nurl = "https://pypi.org/simple/"\n'
            'publish = "https://upload.pypi.org/legacy/"\noidc = true\n'
            '[custom-unmounted]\nflag = "kept-unjudged"\n'
        ),
    )
    cache = tmp_path / "wc-cache"
    _seed_cache_git(
        cache,
        "LOCALHOST_50007",
        "livery",
        (
            "[enforced.forge]\n"
            'kind = "gitea"\n'
            'owner = "livery"\n'
            'url = "http://localhost:50007"\n'
            "[[enforced.registries.python]]\n"
            'url = "http://localhost:50007/api/packages/livery/pypi/simple/"\n'
            'publish = "http://localhost:50007/api/packages/livery/pypi"\n'
            "oidc = false\n"
        ),
    )
    # Simulate CI environment targeting the local forge strictly via CI env vars.
    monkeypatch.setenv("GITHUB_SERVER_URL", "http://localhost:50007")
    monkeypatch.setenv("GITHUB_REPOSITORY", "livery/demo")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(repo))

    assert candidate_targets(repo)[0].forge_url == "http://localhost:50007"
    govern_data = load_contract_unjudged(repo / "workshop.toml", live=True)
    assert govern_data["forge"]["kind"] == "gitea"
    assert govern_data["custom-unmounted"] == {"flag": "kept-unjudged"}

    # Isolated publish reads registries under unjudged(live=True) and honours enforced.
    with unjudged(live=True):
        targets = resolve_registries(repo, "python")
    assert targets[0].publish_url == "http://localhost:50007/api/packages/livery/pypi"
    assert targets[0].oidc is False


def test_ci_workflows_emit_optional_workshop_config_fetch(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    repo = _init_repo(
        tmp_path / "repo",
        origin="http://localhost:50010/livery/demo.git",
        contract=(
            '[workspace]\nname = "demo"\nextensions = ["python"]\n'
            '[forge]\nkind = "gitea"\nowner = "livery"\n'
            'url = "http://localhost:50010"\n'
            '[ci]\nrunners = ["ubuntu-latest"]\n'
        ),
    )
    # Without workshop-config cached, no fetch step is emitted.
    plain_files = generate(repo)
    assert all("Fetch workshop-config" not in text for text in plain_files.values())

    # With workshop-config active, Actions workflows emit the fetch step and
    # minimal jobs never reference secrets.FORGE_TOKEN.
    cache = tmp_path / "wc-cache"
    _seed_cache_git(
        cache,
        "LOCALHOST_50010",
        "livery",
        (
            "[enforced.forge]\n"
            'kind = "gitea"\n'
            'owner = "livery"\n'
            'url = "http://localhost:50010"\n'
        ),
    )
    forget_contracts()
    gitea_files = generate(repo)
    ci_yml = gitea_files[".gitea/workflows/ci.yml"]
    assert "Fetch workshop-config" in ci_yml
    assert "livery/workshop-config.git" in ci_yml
    assert 'GIT_CONFIG_KEY_0="http.${_origin}.extraHeader"' in ci_yml
    assert "AUTHORIZATION: Basic ${_b64}" in ci_yml
    assert "oauth2:${_WC_TOKEN}@" not in ci_yml
    # Minimal PR check leg never exposes secrets.FORGE_TOKEN in its fetch step.
    assert "_WC_TOKEN: ${{ github.token }}" in ci_yml
    import yaml

    parsed_ci = yaml.safe_load(ci_yml)
    for job_name in ("legs", "gate"):
        if job_name in parsed_ci["jobs"]:
            step_names = [s.get("name") for s in parsed_ci["jobs"][job_name]["steps"]]
            assert "Fetch workshop-config" in step_names, (
                f"missing in ci.yml/{job_name}"
            )
    for wf_rel in (
        ".gitea/workflows/govern.yml",
        ".gitea/workflows/warm-cache.yml",
        ".gitea/workflows/audit.yml",
        ".gitea/workflows/maintenance.yml",
        ".gitea/workflows/release.yml",
    ):
        if wf_rel in gitea_files:
            assert "Fetch workshop-config" in gitea_files[wf_rel], wf_rel
    if ".gitea/workflows/govern.yml" in gitea_files:
        govern_yml = gitea_files[".gitea/workflows/govern.yml"]
        assert "_WC_TOKEN: ${{ github.token }}" in govern_yml
        assert "_WC_TOKEN: ${{ secrets.FORGE_ADMIN_TOKEN }}" not in govern_yml

    # GitLab CI also emits the optional fetch script when workshop-config is active.
    _seed_cache_git(
        cache,
        "LOCALHOST_50010",
        "livery",
        (
            "[enforced.forge]\n"
            'kind = "gitlab"\n'
            'owner = "livery"\n'
            'url = "http://localhost:50010"\n'
            '[enforced.ci]\nhost = "gitlab-ci"\nrunners = ["linux"]\n'
        ),
    )
    forget_contracts()
    gitlab_files = generate(repo)
    assert "livery/workshop-config.git" in gitlab_files[".gitlab-ci.yml"]
    assert "WORKSHOP_CONFIG_CACHE_DIR" in gitlab_files[".gitlab-ci.yml"]
    parsed_docs = [
        doc for doc in yaml.safe_load_all(gitlab_files[".gitlab-ci.yml"]) if doc
    ]
    gl_scripts = "\n".join(
        line
        for doc in parsed_docs
        if isinstance(doc, dict)
        for job in doc.values()
        if isinstance(job, dict)
        for line in (job.get("script") or [])
        if isinstance(line, str)
    )
    assert 'GIT_CONFIG_KEY_0="http.${_origin}.extraHeader"' in gl_scripts
    assert "AUTHORIZATION: Basic ${_b64}" in gl_scripts
    assert "gitlab-ci-token:${CI_JOB_TOKEN}@" not in gitlab_files[".gitlab-ci.yml"]

    # Dynamic GitLab child pipeline jobs also fetch workshop-config.
    from livery.workshop import _plan

    child_path = tmp_path / "child.yml"
    _plan._emit_gitlab_child_pipeline(
        repo,
        child_path,
        matrix=_plan._build_matrix(
            (_plan.BaseShard(steps=("lint.ruff",)),),
            {},
            runners=("linux",),
            versions=("3.14",),
            labels={},
        ),
        runner_labels={},
        primary_runner="linux",
        primary_py="3.14",
    )
    child_text = child_path.read_text("utf-8")
    assert child_text.count("AUTHORIZATION: Basic ${_b64}") >= 2


# --- Core [ci] deploy = false skips deploy jobs with narrowing notice --------


def test_ci_deploy_false_skips_deploy_jobs_with_narrowing_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import fail
    from livery.workshop._triggers import Trigger

    repo = _init_repo(
        tmp_path / "repo",
        origin="http://localhost:50008/livery/demo.git",
        contract=(
            '[workspace]\nname = "demo"\nextensions = ["python"]\n'
            "[ci]\ndeploy = false\n"
        ),
    )

    def _refusing_when(_root: Path) -> bool:
        fail("host does not support pages_deploy")

    deploy_job = Job("pages", deploy=True, when=_refusing_when)
    normal_job = Job("gate", deploy=False)
    assert _job_enabled(deploy_job, repo) is False
    assert _job_enabled(normal_job, repo) is True

    fake_trigger = Trigger(
        name="merge",
        workflow="ci.yml",
        events=("push",),
        jobs=(normal_job, deploy_job),
    )
    monkeypatch.setattr(
        "livery.workshop._triggers.triggers", lambda _root: (fake_trigger,)
    )
    skipped = disabled_deploy_jobs(repo)
    assert skipped == ("merge.pages",)
    findings = forge_findings(FakeForge(), repo)
    assert any(
        "ci deploy narrowed: skipping merge.pages ([ci] deploy = false)" in f.what
        for f in findings
    )

    # Flip deploy = true -> deploy job is enabled again.
    (repo / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n[ci]\ndeploy = true\n',
        encoding="utf-8",
    )
    forget_contracts()
    assert disabled_deploy_jobs(repo) == ()
    assert _job_enabled(Job("pages", deploy=True), repo) is True

    # URL parser handles http, https+port, ssh, and ignores blank.
    assert parse_remote_url("git@github.com:liveryhq/livery.git") == (
        "https://github.com",
        "GITHUB_COM",
        "liveryhq",
    )
    assert parse_remote_url(
        "gitea@gitea.humain-studios.com:humain/livery-test.git"
    ) == (
        "https://gitea.humain-studios.com",
        "GITEA_HUMAIN__HSTUDIOS_COM",
        "humain",
    )
    assert parse_remote_url(
        "ssh://gitea@gitea.humain-studios.com:2222/humain/livery-test.git"
    ) == (
        "https://gitea.humain-studios.com:2222",
        "GITEA_HUMAIN__HSTUDIOS_COM_2222",
        "humain",
    )
    assert parse_remote_url("http://user:secret@localhost:3000/livery/app.git") == (
        "http://localhost:3000",
        "LOCALHOST_3000",
        "livery",
    )
    assert parse_remote_url("") is None
    assert repo_cache_dir("LOCALHOST_3000", "livery").name == "workshop-config"


def test_forge_config_merge_receipts_auth_env_and_fetch_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """refresh_forge_config uses git.auth_env and fails on fetch error."""
    import base64
    from types import SimpleNamespace

    from livery.workshop import _forge_config
    from livery.workshop._fragment_engine import Receipts, merge_receipt_books

    assert not hasattr(_forge_config, "_auth_clone_url")

    repo = _init_repo(
        tmp_path / "repo",
        origin="http://localhost:50009/livery/demo.git",
    )
    calls: list[tuple[tuple[str, ...], dict[str, str]]] = []
    cache_dir = repo_cache_dir("LOCALHOST_50009", "livery")

    def _fake_git_call(
        cwd: Path, *args: str, env: dict[str, str] | None = None, **_kw: object
    ) -> object:
        del cwd
        calls.append((args, dict(env or {})))
        if args[:2] == ("clone", "--depth=1"):
            _seed_cache_git(
                tmp_path / "wc-cache",
                "LOCALHOST_50009",
                "livery",
                '[defaults.ci]\nrequired-context = "gate"\n',
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(cache_dir),
                    "remote",
                    "add",
                    "origin",
                    args[2],
                ],
                check=True,
            )
            return SimpleNamespace(code=0, stdout="", stderr="")
        if args == ("remote", "get-url", "origin"):
            return SimpleNamespace(
                code=0,
                stdout="http://oauth2:old-tok@localhost:50009/livery/workshop-config.git\n",
                stderr="",
            )
        if args[:3] == ("remote", "set-url", "origin"):
            return SimpleNamespace(code=0, stdout="", stderr="")
        if args == ("fetch", "origin"):
            return SimpleNamespace(code=128, stdout="", stderr="401 Unauthorized")
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr("livery.git._ops.call", _fake_git_call)

    # 1. Cold clone passes clean URL in argv and origin-scoped Basic auth in env.
    pin = refresh_forge_config(
        repo,
        environ={
            CACHE_DIR_ENV: str(tmp_path / "wc-cache"),
            "FORGE_TOKEN__LOCALHOST_50009": "secret-tok",
        },
    )
    assert pin is not None
    clone_args, clone_env = calls[0]
    assert clone_args[2] == "http://localhost:50009/livery/workshop-config.git"
    assert "secret-tok" not in " ".join(clone_args)
    assert clone_env["GIT_CONFIG_KEY_0"] == "http.http://localhost:50009.extraHeader"
    expected_b64 = base64.b64encode(b"oauth2:secret-tok").decode("ascii")
    assert clone_env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: Basic {expected_b64}"
    assert "secret-tok" not in (cache_dir / ".git" / "config").read_text("utf-8")

    # 2. Online refresh scrubs any legacy @ URL and fails loud on fetch error.
    calls.clear()
    with pytest.raises(Failed, match=r"git fetch from .* failed \(exit 128\): 401"):
        refresh_forge_config(
            repo,
            environ={
                CACHE_DIR_ENV: str(tmp_path / "wc-cache"),
                "FORGE_TOKEN": "rotated-tok",
            },
        )
    assert any(
        args
        == (
            "remote",
            "set-url",
            "origin",
            "http://localhost:50009/livery/workshop-config.git",
        )
        for args, _ in calls
    )

    base = Receipts(forge_config={"forge": "a", "owner": "o", "sha": "1"})
    ours = Receipts(forge_config={"forge": "a", "owner": "o", "sha": "1"})
    theirs = Receipts(forge_config={"forge": "a", "owner": "o", "sha": "2"})
    merged = merge_receipt_books(base, ours, theirs, beside=tmp_path)
    assert merged.forge_config["sha"] == "2"


def test_ci_env_does_not_bleed_into_workspaces_outside_github_workspace(
    tmp_path: Path,
) -> None:
    from livery.workshop._forge_config import candidate_targets

    ci_repo = tmp_path / "ci-checkout"
    ci_repo.mkdir()
    other = tmp_path / "scratch-fixture"
    other.mkdir()
    env = {
        "GITHUB_SERVER_URL": "http://localhost:63472",
        "GITHUB_REPOSITORY": "livery/livery",
        "GITHUB_WORKSPACE": str(ci_repo),
    }
    in_ci = candidate_targets(ci_repo, environ=env)
    assert len(in_ci) == 1 and in_ci[0].owner == "livery"
    assert candidate_targets(other, environ=env) == ()


def test_workshop_config_fetch_script_and_flat_fallback(tmp_path: Path) -> None:
    import base64
    import http.server
    import shutil
    import sys
    import threading

    from livery.workshop._ci_generate import _workshop_config_steps
    from livery.workshop._forge_config import forge_config_stamp, resolve_forge_config

    bash_exe = shutil.which("bash") or "bash"
    if sys.platform == "win32":
        git_exe = shutil.which("git")
        if git_exe:
            git_bash = Path(git_exe).resolve().parent.parent / "bin" / "bash.exe"
            if git_bash.is_file():
                bash_exe = str(git_bash)

    def _git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(cwd), *args], check=True)

    # 1. Serve a real bare git repo over dumb HTTP and verify Basic auth headers.
    src_repo = tmp_path / "wc-src"
    src_repo.mkdir()
    _git(src_repo, "init", "-b", "main")
    _git(src_repo, "config", "user.email", "t@t.invalid")
    _git(src_repo, "config", "user.name", "t")
    config_text = (
        '[enforced.forge]\nkind = "github"\nowner = "livery"\n'
        '[defaults.ci]\nrunners = ["linux"]\n'
    )
    (src_repo / "config.toml").write_text(config_text, encoding="utf-8")
    _git(src_repo, "add", "config.toml")
    _git(src_repo, "commit", "-m", "init config")

    http_root = tmp_path / "http"
    bare_dir = http_root / "livery" / "workshop-config.git"
    bare_dir.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "--bare", str(src_repo), str(bare_dir))
    _git(bare_dir, "update-server-info")

    auth_headers: list[str] = []

    class _Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, directory=str(http_root), **kwargs)  # type: ignore[arg-type]

        def do_GET(self) -> None:
            auth_headers.append(self.headers.get("Authorization", ""))
            super().do_GET()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        from livery.ci import StepSpec

        step = _workshop_config_steps(
            {"workshop_config_repo": "livery/workshop-config"}, "github-actions"
        )[0]
        assert isinstance(step, StepSpec)
        script = step.run
        origin = f"http://127.0.0.1:{port}"
        repo = _init_repo(
            tmp_path / "app",
            origin=f"{origin}/livery/app.git",
            contract='[workspace]\nname = "app"\nextensions = ["python"]\n',
        )
        runner_temp = tmp_path / "runner-temp"
        runner_temp.mkdir()
        github_env = tmp_path / "github_env"
        github_env.write_text("", encoding="utf-8")

        for token_val, expected_user, ci_job_tok in (
            ("gh-tok", "oauth2", ""),
            ("gl-tok", "gitlab-ci-token", "gl-tok"),
        ):
            auth_headers.clear()
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp_path.as_posix(),
                "RUNNER_TEMP": runner_temp.as_posix(),
                "GITHUB_SERVER_URL": origin,
                "GITHUB_REPOSITORY": "livery/app",
                "GITHUB_WORKSPACE": repo.as_posix(),
                "GITHUB_ENV": github_env.as_posix(),
                "_WC_TOKEN": token_val,
            }
            for win_key in ("SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP"):
                if win_key in os.environ:
                    env[win_key] = os.environ[win_key]
            if ci_job_tok:
                env["_WC_JOB_TOKEN"] = ci_job_tok
            res = subprocess.run(
                [bash_exe, "-e", "-c", script],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, res.stderr
            expected_b64 = base64.b64encode(
                f"{expected_user}:{token_val}".encode()
            ).decode("ascii")
            assert f"Basic {expected_b64}" in auth_headers
            expected_root = runner_temp / "workshop-config"
            assert (
                f"WORKSHOP_CONFIG_CACHE_DIR={expected_root.as_posix()}"
                in github_env.read_text("utf-8").replace("\\", "/")
            )
            resolve_env = {
                "WORKSHOP_CONFIG_CACHE_DIR": str(expected_root),
                "GITHUB_SERVER_URL": origin,
                "GITHUB_REPOSITORY": "livery/app",
                "GITHUB_WORKSPACE": str(repo),
            }
            active = resolve_forge_config(repo, environ=resolve_env)
            assert active is not None
            assert active.source == (
                expected_root
                / f"127_0_0_1_{port}"
                / "livery"
                / "workshop-config"
                / "config.toml"
            )
            assert active.enforced == {"forge": {"kind": "github", "owner": "livery"}}
            stamp = forge_config_stamp(repo, environ=resolve_env)
            assert stamp[0] == origin and stamp[1] == "livery" and stamp[-1] is not None
    finally:
        server.shutdown()
        server.server_close()

    # 2. Legacy flat WORKSHOP_CONFIG_CACHE_DIR containing config.toml directly.
    flat_dir = tmp_path / "flat-wc"
    flat_dir.mkdir()
    (flat_dir / "config.toml").write_text(config_text, encoding="utf-8")
    flat_env = {
        "WORKSHOP_CONFIG_CACHE_DIR": str(flat_dir),
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "livery/app",
        "GITHUB_WORKSPACE": str(tmp_path / "app"),
    }
    flat_active = resolve_forge_config(tmp_path / "app", environ=flat_env)
    assert flat_active is not None
    assert flat_active.source == flat_dir / "config.toml"
    assert forge_config_stamp(tmp_path / "app", environ=flat_env)[-1] is not None
