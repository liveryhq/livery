"""Tests for ``fm security.check``, doctor security, and ``workflow.secret.set``."""

from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest

from livery.footman import Failed
from livery.forge import (
    Capability,
    EnvironmentConfig,
    RepoConfig,
    Repository,
)
from livery.forge.testing import FakeForge
from livery.workshop._ci_generate import generate
from livery.workshop._governance import codeowners_file, place_secret, remove_secret
from livery.workshop._security import (
    format_tier_summary,
    live_security_findings,
    offline_security_findings,
    security_findings,
)

ALL_CAPABILITIES: frozenset[Capability] = frozenset(get_args(Capability))


def _make_workspace(
    tmp_path: Path,
    *,
    kind: str = "github",
    approvals: int = 1,
    owners: bool = True,
    env_overrides: str = "",
) -> Path:
    root = tmp_path / f"ws-{kind}"
    root.mkdir(parents=True)
    owners_block = (
        f'\n[owners]\nusers = ["alice"]\napprovals = {approvals}\n' if owners else ""
    )
    (root / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        f'[forge]\nkind = "{kind}"\nowner = "acme"\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n'
        f"{env_overrides}{owners_block}"
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n'
    )
    pkg = root / "packages" / "core"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "demo-core"\n\n[owners]\nusers = ["bob"]\n'
    )
    (pkg / "pyproject.toml").write_text('[project]\nname = "demo-core"\n')

    rendered = codeowners_file(root)
    if rendered is not None:
        target = root / rendered.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered.content, encoding="utf-8")

    for rel, content in generate(root).items():
        wf = root / rel
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text(content, encoding="utf-8")
    return root


# --- offline checks -----------------------------------------------------------


def test_clean_github_workspace_passes_offline_security_checks(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    findings = offline_security_findings(root)
    assert [f for f in findings if f.found] == []
    texts = [f.what for f in findings]
    assert any("requires 1 approval(s)" in t for t in texts)
    assert any("all" in t and "privileged paths guarded" in t for t in texts)
    assert any("Tier 1 jobs run isolated" in t for t in texts)


def test_approvals_zero_reports_solo_unprotected_mode_without_false_green(
    tmp_path: Path,
) -> None:
    root = _make_workspace(tmp_path, kind="github", approvals=0)
    findings = offline_security_findings(root)
    assert [f for f in findings if f.found] == []
    assert any("solo/unprotected mode" in f.what for f in findings)


def test_missing_root_owners_fails_offline_security_check(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path, kind="github", owners=False)
    findings = offline_security_findings(root)
    failing = [f for f in findings if f.found]
    assert any("no root [owners] declared" in f.found for f in failing)


def test_shadowed_privileged_path_in_codeowners_fails(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    co_path = root / ".github" / "CODEOWNERS"
    # Appending a wildcard or overriding rule after governance shadows root paths.
    co_path.write_text(co_path.read_text("utf-8") + "/workshop.toml @bob\n")
    findings = offline_security_findings(root)
    failing = [f for f in findings if f.found]
    assert any("/workshop.toml is shadowed" in f.found for f in failing)


def test_gitlab_missing_governance_path_fails(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path, kind="gitlab", approvals=1)
    co_path = root / ".gitlab" / "CODEOWNERS"
    filtered = "\n".join(
        line
        for line in co_path.read_text("utf-8").splitlines()
        if not line.startswith("/uv.lock ")
    )
    co_path.write_text(filtered + "\n", encoding="utf-8")
    findings = offline_security_findings(root)
    failing = [f for f in findings if f.found]
    assert any("/uv.lock is not guarded in [governance]" in f.found for f in failing)


def test_workflow_secret_wiring_and_unisolated_jobs_fail(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    ci_path = root / ".github" / "workflows" / "ci.yml"
    ci_text = ci_path.read_text("utf-8")
    # Simulate legacy .repo.env -> secrets.* wiring on PR test job.
    ci_text = ci_text.replace(
        "      - name: Check\n",
        "      - name: Check\n"
        "        env:\n"
        "          RUNG_CUSTOM: ${{ secrets.CUSTOM }}\n",
    )
    ci_text = ci_text.replace(
        "  test:\n",
        "  test:\n    permissions:\n      contents: write\n",
    )
    ci_path.write_text(ci_text, encoding="utf-8")

    gov_path = root / ".github" / "workflows" / "govern.yml"
    gov_text = gov_path.read_text("utf-8").replace(
        "livery.workshop._govern_entry",
        "setup.sh github",
    )
    gov_path.write_text(gov_text, encoding="utf-8")

    rel_path = root / ".github" / "workflows" / "release.yml"
    rel_text = rel_path.read_text("utf-8").replace(
        "git merge-base --is-ancestor", "true"
    )
    rel_path.write_text(rel_text, encoding="utf-8")

    findings = offline_security_findings(root)
    found_msgs = [f.found for f in findings if f.found]
    assert any("wires .repo.env keys via secrets.*" in m for m in found_msgs)
    assert any("PR-reachable job 'test'" in m and "CUSTOM" in m for m in found_msgs)
    assert any("requests contents: write" in m for m in found_msgs)
    assert any("govern job" in m and "not isolated" in m for m in found_msgs)
    assert any("lacks inputs.ref ancestry verification" in m for m in found_msgs)


def test_tier_summary_explicitly_warns_about_tier_2_package_contributors(
    tmp_path: Path,
) -> None:
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    summary = format_tier_summary(root)
    assert "Tier 1" in summary
    assert "Tier 2" in summary
    assert "Tier 3" in summary
    assert "any contributor who can merge package code can read Tier 2" in summary


# --- live checks --------------------------------------------------------------


def _fake_github_repo(
    *,
    approvals: int = 1,
    codeowner: bool = True,
    dismiss: bool = True,
    contexts: tuple[str, ...] = ("gate",),
    envs: tuple[EnvironmentConfig, ...] = (
        EnvironmentConfig("govern", True),
        EnvironmentConfig("automation", True),
        EnvironmentConfig("publish", True),
    ),
    repo_secrets: dict[str, str] | None = None,
    env_secrets: dict[str, dict[str, str]] | None = None,
) -> tuple[FakeForge, Repository]:
    fake = FakeForge()
    fake.create_repo("acme", "demo", private=True, description="t")
    repo = fake.repository("acme", "demo")
    repo.configure(
        RepoConfig(
            required_contexts=contexts,
            min_approvals=approvals,
            require_codeowner_review=codeowner,
            dismiss_stale_reviews=dismiss,
            environments=envs,
            secrets=repo_secrets,
            environment_secrets=env_secrets,
        )
    )
    return fake, repo


def test_live_github_clean_config_passes(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    fake, repo = _fake_github_repo(
        env_secrets={
            "govern": {"FORGE_ADMIN_TOKEN": "admin"},
            "automation": {"FORGE_TOKEN": "automation"},
            "publish": {"PYPI_TOKEN": "pypi"},
        }
    )
    findings = live_security_findings(root, fake, repo)
    assert [f for f in findings if f.found] == []
    assert any(
        "environment govern:" in f.what and "FORGE_ADMIN_TOKEN" in f.what
        for f in findings
    )
    assert any(
        "environment automation:" in f.what and "FORGE_TOKEN" in f.what
        for f in findings
    )


def test_live_github_repo_scoped_admin_token_and_missing_dismiss_fail(
    tmp_path: Path,
) -> None:
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    fake, repo = _fake_github_repo(
        dismiss=False,
        envs=(
            EnvironmentConfig("govern", False),
            EnvironmentConfig("automation", True),
        ),
        repo_secrets={"FORGE_ADMIN_TOKEN": "leaked-scope"},
    )
    findings = live_security_findings(root, fake, repo)
    found_msgs = [f.found for f in findings if f.found]
    assert any("dismiss_stale_reviews is disabled" in m for m in found_msgs)
    assert any("environment 'govern' is not restricted" in m for m in found_msgs)
    assert any("environment 'publish' is missing" in m for m in found_msgs)
    assert any("repository-scoped secret FORGE_ADMIN_TOKEN" in m for m in found_msgs)


def test_live_gitlab_free_warns_and_flags_unprotected_variables(
    tmp_path: Path,
) -> None:
    root = _make_workspace(tmp_path, kind="gitlab", approvals=1)
    fake = FakeForge(
        capabilities=tuple(ALL_CAPABILITIES - {"min_approvals", "required_contexts"})
    )
    fake.create_repo("acme", "demo", private=True, description="t")
    repo = fake.repository("acme", "demo")
    # Unprotected repository secret (protected=False).
    repo.configure(RepoConfig(secrets={"FORGE_ADMIN_TOKEN": "unprotected"}))
    findings = live_security_findings(root, fake, repo)
    assert any(
        "gitlab-free:" in f.what
        and "CODEOWNERS" in f.what
        and "reset_approvals_on_push" in f.what
        and "Maintainer-only" in f.what
        for f in findings
    )
    assert any(
        "CI variable FORGE_ADMIN_TOKEN is unprotected" in f.found
        for f in findings
        if f.found
    )


def test_live_gitea_warns_about_unscoped_actions_secrets(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path, kind="gitea", approvals=1)
    fake = FakeForge(capabilities=tuple(ALL_CAPABILITIES - {"scoped_secrets"}))
    fake.create_repo("acme", "demo", private=True, description="t")
    repo = fake.repository("acme", "demo")
    repo.configure(
        RepoConfig(
            required_contexts=("ci / gate (pull_request)",),
            min_approvals=1,
            require_codeowner_review=True,
            dismiss_stale_reviews=True,
        )
    )
    findings = live_security_findings(root, fake, repo)
    assert [f for f in findings if f.found] == []
    assert any(
        "gitea:" in f.what
        and "fork-only" in f.what
        and "read-only CI" in f.what
        and "FORGE_ADMIN_TOKEN" in f.what
        and "workflow.configure" in f.what
        for f in findings
    )


# --- workflow.secret.set placement helper -------------------------------------


def test_place_secret_github_places_in_protected_environment(tmp_path: Path) -> None:
    root = _make_workspace(
        tmp_path,
        kind="github",
        env_overrides='[ci.environments]\ngovern = "sec-admin"\n',
    )
    fake = FakeForge()
    fake.create_repo("acme", "demo", private=True, description="t")
    repo = fake.repository("acme", "demo")

    msg = place_secret(
        root, "FORGE_ADMIN_TOKEN", "top-secret-value", forge=fake, repo=repo
    )
    assert "sec-admin" in msg
    assert "top-secret-value" not in msg
    assert repo.secret_names() == ()
    assert [s.name for s in repo.secret_names(environment="sec-admin")] == [
        "FORGE_ADMIN_TOKEN"
    ]
    assert any(
        e.name == "sec-admin" and e.protected_branches_only for e in repo.environments()
    )

    # Unknown secret without --environment refuses rather than writing repo scope.
    with pytest.raises(Failed, match="no default GitHub environment"):
        place_secret(root, "CUSTOM_TOKEN", "val", forge=fake, repo=repo)
    assert repo.secret_names() == ()


def test_place_secret_gitlab_and_gitea_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gl_root = _make_workspace(tmp_path, kind="gitlab")
    gl_fake = FakeForge()
    gl_fake.create_repo("acme", "demo", private=True, description="t")
    gl_repo = gl_fake.repository("acme", "demo")
    msg = place_secret(
        gl_root, "FORGE_ADMIN_TOKEN", "gl-secret", forge=gl_fake, repo=gl_repo
    )
    assert "protected=True" in msg
    assert "gl-secret" not in msg
    assert any(
        s.name == "FORGE_ADMIN_TOKEN" and s.protected
        for s in gl_repo.secret_names(environment="govern")
    )

    gt_root = _make_workspace(tmp_path, kind="gitea")
    gt_fake = FakeForge(capabilities=tuple(ALL_CAPABILITIES - {"scoped_secrets"}))
    gt_fake.create_repo("acme", "demo", private=True, description="t")
    gt_repo = gt_fake.repository("acme", "demo")
    with pytest.raises(Failed, match="lacks branch-scoped CI secrets"):
        place_secret(
            gt_root, "FORGE_ADMIN_TOKEN", "gt-secret", forge=gt_fake, repo=gt_repo
        )

    # Explicit repo_scope=True stores at repository scope on Gitea.
    with pytest.raises(Failed, match="either --environment or --repo"):
        place_secret(
            gt_root,
            "FORGE_TOKEN",
            "gt-secret",
            environment="automation",
            repo_scope=True,
            forge=gt_fake,
            repo=gt_repo,
        )
    repo_msg = place_secret(
        gt_root,
        "FORGE_TOKEN",
        "gt-secret",
        repo_scope=True,
        forge=gt_fake,
        repo=gt_repo,
    )
    assert "repository scope" in repo_msg
    assert "gt-secret" not in repo_msg
    assert any(s.name == "FORGE_TOKEN" for s in gt_repo.secret_names())

    from livery.forge import ForgeError

    def _boom_configure(_cfg: RepoConfig) -> None:
        raise ForgeError("denied")

    gt_repo_err = gt_fake.repository("acme", "demo")
    monkeypatch.setattr(gt_repo_err, "configure", _boom_configure)
    with pytest.raises(Failed, match="failed to store secret FORGE_TOKEN"):
        place_secret(
            gt_root,
            "FORGE_TOKEN",
            "gt-secret",
            repo_scope=True,
            forge=gt_fake,
            repo=gt_repo_err,
        )


def test_remove_secret_github_gitlab_gitea_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.forge import ForgeError, RepoConfig

    root = _make_workspace(
        tmp_path,
        kind="github",
        env_overrides='[ci.environments]\ngovern = "sec-admin"\n',
    )
    fake = FakeForge()
    fake.create_repo("acme", "demo", private=True, description="t")
    repo = fake.repository("acme", "demo")
    place_secret(root, "FORGE_ADMIN_TOKEN", "v1", forge=fake, repo=repo)
    place_secret(root, "CUSTOM_TOKEN", "v2", environment="pypi", forge=fake, repo=repo)
    repo.configure(RepoConfig(secrets={"PYPI_TOKEN": "legacy"}))

    # Validation refusals.
    with pytest.raises(Failed, match="must be non-empty"):
        remove_secret(root, "   ", forge=fake, repo=repo)
    with pytest.raises(Failed, match="either --environment or --repo"):
        remove_secret(
            root,
            "PYPI_TOKEN",
            environment="pypi",
            repo_scope=True,
            forge=fake,
            repo=repo,
        )
    with pytest.raises(Failed, match="no default GitHub environment"):
        remove_secret(root, "CUSTOM_TOKEN", forge=fake, repo=repo)

    # Role-resolved environment deletion.
    msg = remove_secret(root, "FORGE_ADMIN_TOKEN", forge=fake, repo=repo)
    assert "sec-admin" in msg
    assert repo.secret_names(environment="sec-admin") == ()

    # Explicit environment deletion.
    msg = remove_secret(root, "CUSTOM_TOKEN", environment="pypi", forge=fake, repo=repo)
    assert "pypi" in msg
    assert repo.secret_names(environment="pypi") == ()

    # Repo-scoped deletion (legacy secret cleanup).
    msg = remove_secret(root, "PYPI_TOKEN", repo_scope=True, forge=fake, repo=repo)
    assert "repository scope" in msg
    assert repo.secret_names() == ()

    # Default admin_repository / admin_forge resolution when forge/repo omitted.
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _root: (repo, "FORGE_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_forge",
        lambda _root: (fake, "FORGE_ADMIN_TOKEN"),
    )
    assert "repository scope" in remove_secret(root, "PYPI_TOKEN", repo_scope=True)

    # ForgeError surfaced cleanly.
    def _boom(name: str, *, environment: str = "") -> None:
        del name, environment
        raise ForgeError("forbidden", status=403)

    monkeypatch.setattr(repo, "delete_secret", _boom)
    with pytest.raises(Failed, match="failed to delete secret PYPI_TOKEN"):
        remove_secret(root, "PYPI_TOKEN", repo_scope=True, forge=fake, repo=repo)

    # GitLab: deletes project CI variables (both role-mapped and custom).
    gl_root = _make_workspace(tmp_path, kind="gitlab")
    gl_fake = FakeForge()
    gl_fake.create_repo("acme", "demo", private=True, description="t")
    gl_repo = gl_fake.repository("acme", "demo")
    place_secret(gl_root, "FORGE_ADMIN_TOKEN", "v1", forge=gl_fake, repo=gl_repo)
    place_secret(gl_root, "CUSTOM_VAR", "v2", forge=gl_fake, repo=gl_repo)
    assert "project CI variables" in remove_secret(
        gl_root, "FORGE_ADMIN_TOKEN", forge=gl_fake, repo=gl_repo
    )
    assert "project CI variables" in remove_secret(
        gl_root, "CUSTOM_VAR", forge=gl_fake, repo=gl_repo
    )
    assert gl_repo.secret_names(environment="govern") == ()
    assert gl_repo.secret_names(environment="protected") == ()

    # Gitea: refuses environment scope without --repo; succeeds with --repo.
    gt_root = _make_workspace(tmp_path, kind="gitea")
    gt_fake = FakeForge(capabilities=tuple(ALL_CAPABILITIES - {"scoped_secrets"}))
    gt_fake.create_repo("acme", "demo", private=True, description="t")
    gt_repo = gt_fake.repository("acme", "demo")
    gt_repo.configure(RepoConfig(secrets={"PYPI_TOKEN": "gt"}))
    with pytest.raises(Failed, match="lacks branch-scoped CI secrets"):
        remove_secret(gt_root, "PYPI_TOKEN", forge=gt_fake, repo=gt_repo)
    assert "repository scope" in remove_secret(
        gt_root, "PYPI_TOKEN", repo_scope=True, forge=gt_fake, repo=gt_repo
    )
    assert gt_repo.secret_names() == ()


def test_inline_tomllib_heredoc_in_isolated_job_fails_offline_security_check(
    tmp_path: Path,
) -> None:
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    gov_path = root / ".github" / "workflows" / "govern.yml"
    gov_text = gov_path.read_text("utf-8")
    assert "tomllib" not in gov_text
    assert "uv run --no-config --isolated --no-project" in gov_text
    gov_path.write_text(
        gov_text.replace(
            "uv run --no-config --isolated --no-project",
            "python3 -I -c 'import tomllib'"
            " # uv run --no-config --isolated --no-project",
        ),
        encoding="utf-8",
    )
    findings = offline_security_findings(root)
    failing = [f.found for f in findings if f.found]
    assert any("govern job" in msg and "not isolated" in msg for msg in failing)


def test_queue_workflow_isolation_checked_offline_on_github_and_gitlab(
    tmp_path: Path,
) -> None:
    # GitHub Actions: queue.yml verified for environment: automation and python3 -I.
    gh_root = _make_workspace(tmp_path, kind="github", approvals=1)
    (gh_root / "workshop.toml").write_text(
        (gh_root / "workshop.toml")
        .read_text("utf-8")
        .replace("extensions = []", 'extensions = ["queue"]'),
        encoding="utf-8",
    )
    q_path = gh_root / ".github" / "workflows" / "queue.yml"
    valid_queue = (
        "name: queue\n"
        "jobs:\n"
        "  queue:\n"
        "    environment: automation\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: uv run --no-config --isolated --no-project"
        " --with livery-extensions-queue"
        " -- python3 -I -m livery.extensions.queue._entry\n"
    )
    q_path.write_text(valid_queue, encoding="utf-8")
    assert [f for f in offline_security_findings(gh_root) if f.found] == []

    # Missing environment fails.
    q_path.write_text(
        valid_queue.replace("    environment: automation\n", ""), encoding="utf-8"
    )
    assert any(
        f.found and "queue job" in f.found and "environment: automation" in f.found
        for f in offline_security_findings(gh_root)
    )

    # Non-isolated command (setup.sh) fails.
    q_path.write_text(
        valid_queue.replace(
            "uv run --no-config --isolated --no-project", "bash setup.sh github"
        ),
        encoding="utf-8",
    )
    assert any(
        f.found and "queue job" in f.found and "isolated under python3 -I" in f.found
        for f in offline_security_findings(gh_root)
    )

    # GitLab CI: non-isolated queue job fails.
    gl_root = _make_workspace(tmp_path, kind="gitlab", approvals=1)
    (gl_root / "workshop.toml").write_text(
        (gl_root / "workshop.toml")
        .read_text("utf-8")
        .replace("extensions = []", 'extensions = ["queue"]'),
        encoding="utf-8",
    )
    gl_path = gl_root / ".gitlab-ci.yml"
    gl_path.write_text(
        gl_path.read_text("utf-8")
        + "\nqueue:\n  stage: release\n  script:\n    - source setup.sh gitlab\n",
        encoding="utf-8",
    )
    assert any(
        f.found and "queue job" in f.found and "isolated under python3 -I" in f.found
        for f in offline_security_findings(gl_root)
    )


def test_security_check_refuses_privileged_job_reachable_from_queue_branch(
    tmp_path: Path,
) -> None:
    """Offline security.check refuses privileged jobs reachable on livery-queue/**."""
    from livery.workshop._contract import unjudged

    # 1. GitHub Actions: ci.yml admitting livery-queue/** with tightened refs passes.
    gh_root = _make_workspace(tmp_path, kind="github", approvals=1)
    ci_path = gh_root / ".github" / "workflows" / "ci.yml"
    clean_ci = ci_path.read_text("utf-8").replace(
        "    branches: [main]\n",
        "    branches: [main, 'livery-queue/**']\n",
    )
    ci_path.write_text(clean_ci, encoding="utf-8")
    assert [f for f in offline_security_findings(gh_root) if f.found] == []

    # 1a. Adding a privileged govern job to ci.yml with bare push makes
    # environment: govern / FORGE_ADMIN_TOKEN reachable from
    # livery-queue/** -> MUST FAIL.
    weak_govern = (
        clean_ci
        + "  govern:\n"
        + "    if: github.event_name == 'push'\n"
        + "    environment: govern\n"
        + "    runs-on: ubuntu-latest\n"
        + "    steps:\n"
        + "      - run: echo ok\n"
        + "        env:\n"
        + "          FORGE_ADMIN_TOKEN: ${{ secrets.FORGE_ADMIN_TOKEN }}\n"
    )
    ci_path.write_text(weak_govern, encoding="utf-8")
    govern_findings = [f.found for f in offline_security_findings(gh_root) if f.found]
    assert any("livery-queue/**" in msg and "govern" in msg for msg in govern_findings)

    # 1b. A pages deploy job without github.ref == 'refs/heads/main' -> MUST FAIL.
    weak_pages = (
        clean_ci
        + "  pages:\n"
        + "    if: always() && needs.gate.result == 'success'"
        + " && github.event_name == 'push'\n"
        + "    permissions:\n"
        + "      pages: write\n"
        + "    environment:\n"
        + "      name: github-pages\n"
        + "    runs-on: ubuntu-latest\n"
        + "    steps:\n"
        + "      - uses: actions/deploy-pages@"
        + "d6db90164ac5ed86f2b6aed7e0febac5b3c0c03e\n"
    )
    ci_path.write_text(weak_pages, encoding="utf-8")
    pages_findings = [f.found for f in offline_security_findings(gh_root) if f.found]
    assert any("livery-queue/**" in msg and "pages" in msg for msg in pages_findings)

    # 1c. A step uploading pages artifact inside gate without main-ref guard -> FAIL.
    weak_gate_pages = (
        clean_ci
        + "      - uses: actions/upload-pages-artifact@"
        + "7b1f4a764d45c48632c6b24a0339c27f5614fb0b\n"
        + "        if: github.event_name == 'push'\n"
    )
    ci_path.write_text(weak_gate_pages, encoding="utf-8")
    gate_findings = [f.found for f in offline_security_findings(gh_root) if f.found]
    assert any("livery-queue/**" in msg and "gate" in msg for msg in gate_findings)

    # 1d. Any workflow exposing FORGE_TOKEN or PYPI_TOKEN on livery-queue/** -> FAIL.
    ci_path.write_text(clean_ci, encoding="utf-8")
    leaked_wf = gh_root / ".github" / "workflows" / "leaked.yml"
    leaked_wf.write_text(
        "name: leaked\n"
        "on:\n"
        "  push:\n"
        "    branches: [main, 'livery-queue/**']\n"
        "jobs:\n"
        "  publish_oops:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - env:\n"
        "          UV_PUBLISH_TOKEN: ${{ secrets.PYPI_TOKEN }}\n"
        "          FORGE_TOKEN: ${{ secrets.FORGE_TOKEN }}\n"
        "        run: echo oops\n",
        encoding="utf-8",
    )
    leaked_findings = [f.found for f in offline_security_findings(gh_root) if f.found]
    assert any(
        "livery-queue/**" in msg and "publish_oops" in msg for msg in leaked_findings
    )
    leaked_wf.unlink()

    # 2. GitLab CI: batched .gitlab-ci.yml passes cleanly, while a privileged job
    # matching livery-queue/ or unguarded push -> MUST FAIL.
    gl_root = _make_workspace(tmp_path, kind="gitlab", approvals=1)
    ws_toml = gl_root / "workshop.toml"
    ws_toml.write_text(
        ws_toml.read_text("utf-8").replace("extensions = []", 'extensions = ["queue"]')
        + '\n[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    with unjudged():
        gl_files = generate(gl_root)
    gl_path = gl_root / ".gitlab-ci.yml"
    gl_path.write_text(gl_files[".gitlab-ci.yml"], encoding="utf-8")
    with unjudged():
        assert [f for f in offline_security_findings(gl_root) if f.found] == []

    # Mutate govern in .gitlab-ci.yml to also trigger on livery-queue/.
    bad_rule = (
        "    - if: '$CI_COMMIT_BRANCH =~ /^livery-queue\\//"
        ' && $CI_PIPELINE_SOURCE == "push"\'\n'
    )
    prefix, govern_tail = gl_files[".gitlab-ci.yml"].split("\ngovern:\n", 1)
    bad_govern_tail = govern_tail.replace(
        "  rules:\n",
        "  rules:\n" + bad_rule,
        1,
    )
    bad_gl = f"{prefix}\ngovern:\n{bad_govern_tail}"
    gl_path.write_text(bad_gl, encoding="utf-8")
    with unjudged():
        gl_findings = [f.found for f in offline_security_findings(gl_root) if f.found]
    assert any("livery-queue/**" in msg and "govern" in msg for msg in gl_findings)


# --- admin ladder & CI gating for security_findings ---------------------------


def _clear_ci_and_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CI",
        "GITHUB_ACTIONS",
        "GITLAB_CI",
        "GITEA_ACTIONS",
        "FORGE_TOKEN",
        "FORGE_TOKEN__GITHUB_COM",
        "FORGE_ADMIN_TOKEN",
        "FORGE_ADMIN_TOKEN__GITHUB_COM",
    ):
        monkeypatch.delenv(name, raising=False)


def test_security_findings_skips_live_checks_in_non_admin_ci(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """In non-admin CI (scheduled.yml), skip live checks rather than false-failing."""
    from livery.footman import Finding
    from livery.forge import Forge
    from livery.workshop import _security

    root = _make_workspace(tmp_path, kind="github", approvals=1)
    _clear_ci_and_token_env(monkeypatch)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("FORGE_TOKEN", "non-admin-automation-token")

    called: list[str] = []

    def _record_live(_r: Path, _f: Forge, _repo: Repository) -> list[Finding]:
        called.append("live")
        return []

    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge",
        lambda _r: (_ for _ in ()).throw(AssertionError("this_forge must not run")),
    )
    monkeypatch.setattr(_security, "live_security_findings", _record_live)

    findings = security_findings(root)
    assert called == []
    assert [f for f in findings if f.found] == []
    assert any("requires 1 approval(s)" in f.what for f in findings)
    assert any(
        "skipped" in f.what and "no admin credential in CI" in f.what for f in findings
    )
    assert not any("has no branch protection" in f.found for f in findings)

    # `fm security.check` prints WARN for the skipped live check and exits cleanly.
    monkeypatch.setattr(_security, "workspace_root", lambda start=None: root)
    _security.security_check(offline=False)
    out = capsys.readouterr().out
    assert "WARN  security: live checks skipped (no admin credential in CI;" in out
    assert "FAIL" not in out

    # Defensive guard: even if admin_forge returns a fallback with empty armed_var,
    # live checks are skipped in CI rather than failing on an unprotected view.
    fake = FakeForge()
    fake.create_repo("acme", "demo", private=True, description="t")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_forge",
        lambda _r: (fake, ""),
    )
    fallback_findings = security_findings(root)
    assert called == []
    assert [f for f in fallback_findings if f.found] == []
    assert any(
        "skipped" in f.what and "no admin credential in CI" in f.what
        for f in fallback_findings
    )


def test_security_findings_runs_live_checks_in_ci_when_admin_credential_armed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In CI with FORGE_ADMIN_TOKEN armed, live checks run using the admin token."""
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    _clear_ci_and_token_env(monkeypatch)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("FORGE_TOKEN", "everyday-non-admin")
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "ci-admin-secret")

    fake, _repo = _fake_github_repo(
        env_secrets={
            "govern": {"FORGE_ADMIN_TOKEN": "admin"},
            "automation": {"FORGE_TOKEN": "automation"},
            "publish": {"PYPI_TOKEN": "pypi"},
        }
    )
    seen_tokens: list[str | None] = []

    def fake_connect(kind: str, url: str, token: str | None) -> FakeForge:
        seen_tokens.append(token)
        return fake

    monkeypatch.setattr("livery.workshop._forge_lane._connect", fake_connect)
    monkeypatch.setattr(
        "livery.workshop._forge_lane.forge_repository", lambda _r: "demo"
    )

    findings = security_findings(root)
    assert seen_tokens and all(tok == "ci-admin-secret" for tok in seen_tokens)
    assert [f for f in findings if f.found] == []
    assert any(
        "security: live: forge protection and secret scopes verified" in f.what
        for f in findings
    )

    # Confirm a real protection gap IS caught when admin credentials are armed in CI.
    unprotected = FakeForge()
    unprotected.create_repo("acme", "demo", private=True, description="t")
    monkeypatch.setattr(
        "livery.workshop._forge_lane._connect", lambda _k, _u, _t: unprotected
    )
    bad_findings = security_findings(root)
    assert any(
        f.found and "default branch 'main' has no branch protection" in f.found
        for f in bad_findings
    )


def test_security_findings_on_desk_prefers_admin_token_and_falls_back_to_everyday(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a maintainer's desk, use FORGE_ADMIN_TOKEN if set, else the everyday token."""
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    _clear_ci_and_token_env(monkeypatch)

    fake, _repo = _fake_github_repo(
        env_secrets={
            "govern": {"FORGE_ADMIN_TOKEN": "admin"},
            "automation": {"FORGE_TOKEN": "automation"},
            "publish": {"PYPI_TOKEN": "pypi"},
        }
    )
    seen_tokens: list[str | None] = []

    def fake_connect(kind: str, url: str, token: str | None) -> FakeForge:
        seen_tokens.append(token)
        return fake

    monkeypatch.setattr("livery.workshop._forge_lane._connect", fake_connect)
    monkeypatch.setattr(
        "livery.workshop._forge_lane.forge_repository", lambda _r: "demo"
    )

    # Split desk credentials: FORGE_ADMIN_TOKEN takes precedence over FORGE_TOKEN.
    monkeypatch.setenv("FORGE_TOKEN", "desk-everyday")
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "desk-admin")
    findings = security_findings(root)
    assert seen_tokens and all(tok == "desk-admin" for tok in seen_tokens)
    assert [f for f in findings if f.found] == []
    assert any(
        "security: live: forge protection and secret scopes verified" in f.what
        for f in findings
    )

    # Desk fallback: when FORGE_ADMIN_TOKEN is unset, fall back to FORGE_TOKEN.
    seen_tokens.clear()
    monkeypatch.delenv("FORGE_ADMIN_TOKEN")
    findings = security_findings(root)
    assert seen_tokens and all(tok == "desk-everyday" for tok in seen_tokens)
    assert [f for f in findings if f.found] == []
    assert any(
        "security: live: forge protection and secret scopes verified" in f.what
        for f in findings
    )


def test_security_derives_extension_and_registry_credentials_dynamically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extension-declared and registry token-env secrets flow into security checks."""
    from livery.workshop import _triggers
    from livery.workshop._security import (
        declared_privileged_secrets,
        secret_environment_map,
    )
    from livery.workshop._triggers import WorkshopCredentialSpec as CredentialSpec

    monkeypatch.setitem(
        _triggers._DECLARED_CREDENTIALS,
        "acme-ext",
        (
            CredentialSpec(
                name="acme",
                access="write",
                reads_as="ACME_DEPLOY_TOKEN",
                secret="ACME_DEPLOY_TOKEN",
                extension="acme-ext",
            ),
        ),
    )

    root = _make_workspace(tmp_path, kind="gitlab", approvals=1)
    ws_toml = root / "workshop.toml"
    ws_toml.write_text(
        ws_toml.read_text("utf-8") + "\n[[registries.python]]\n"
        'url = "https://pypi.corp.example/simple"\n'
        'token-env = "CORP_PYPI_TOKEN"\n',
        encoding="utf-8",
    )

    priv = declared_privileged_secrets(root)
    assert "ACME_DEPLOY_TOKEN" in priv
    assert "CORP_PYPI_TOKEN" in priv
    env_map = secret_environment_map(root)
    assert env_map["ACME_DEPLOY_TOKEN"] == "automation"
    assert env_map["CORP_PYPI_TOKEN"] == "publish"

    # GitLab live check flags BOTH extension and registry secrets when unprotected.
    fake = FakeForge()
    fake.create_repo("acme", "demo", private=True, description="t")
    repo = fake.repository("acme", "demo")
    repo.configure(
        RepoConfig(
            secrets={
                "ACME_DEPLOY_TOKEN": "unprotected-ext",
                "CORP_PYPI_TOKEN": "unprotected-pypi",
            }
        )
    )
    live_msgs = [f.found for f in live_security_findings(root, fake, repo) if f.found]
    assert any("ACME_DEPLOY_TOKEN is unprotected" in m for m in live_msgs)
    assert any("CORP_PYPI_TOKEN is unprotected" in m for m in live_msgs)

    # GitHub place_secret routes both automatically without --environment.
    gh_root = _make_workspace(tmp_path / "gh", kind="github", approvals=1)
    gh_ws = gh_root / "workshop.toml"
    gh_ws.write_text(
        gh_ws.read_text("utf-8") + "\n[[registries.python]]\n"
        'url = "https://pypi.corp.example/simple"\n'
        'token-env = "CORP_PYPI_TOKEN"\n',
        encoding="utf-8",
    )
    gh_fake = FakeForge()
    gh_fake.create_repo("acme", "demo", private=True, description="t")
    gh_repo = gh_fake.repository("acme", "demo")
    assert "automation" in place_secret(
        gh_root, "ACME_DEPLOY_TOKEN", "v1", forge=gh_fake, repo=gh_repo
    )
    assert "publish" in place_secret(
        gh_root, "CORP_PYPI_TOKEN", "v2", forge=gh_fake, repo=gh_repo
    )


def test_security_catches_pr_secret_syntaxes_arbitrary_job_inputs_and_actions_write(
    tmp_path: Path,
) -> None:
    """Catch ||/bracket secrets, arbitrary PR jobs, actions: write, inputs in run."""
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    ci_path = root / ".github" / "workflows" / "ci.yml"
    ci_text = ci_path.read_text("utf-8")
    ci_path.write_text(
        ci_text
        + "\n  custom_pr_job:\n"
        + "    runs-on: ubuntu-latest\n"
        + "    permissions:\n"
        + "      contents: read\n"
        + "      actions: write\n"
        + "    steps:\n"
        + "      - env:\n"
        + "          COMBINED: ${{ secrets.ALPHA || secrets.BETA }}\n"
        + "          BRACKETED: ${{ secrets['GAMMA'] }}\n"
        + "        run: echo hi\n",
        encoding="utf-8",
    )
    rel_path = root / ".github" / "workflows" / "release.yml"
    rel_text = rel_path.read_text("utf-8")
    rel_path.write_text(
        rel_text
        + "\n      - name: Unsafe multiline\n"
        + "        run: |\n"
        + "          echo ${{ inputs.workshop }}\n",
        encoding="utf-8",
    )

    found_msgs = [f.found for f in offline_security_findings(root) if f.found]
    assert any(
        "PR-reachable job 'custom_pr_job'" in m
        and "ALPHA" in m
        and "BETA" in m
        and "GAMMA" in m
        for m in found_msgs
    )
    assert any(
        "PR-reachable job 'custom_pr_job'" in m and "actions: write" in m
        for m in found_msgs
    )
    assert any(
        "release.yml" in m and "expands untrusted inputs.* directly inside run:" in m
        for m in found_msgs
    )


def test_security_catches_missing_tier1_jobs_missing_flags_and_uv_build_drift(
    tmp_path: Path,
) -> None:
    """Catch deleted Tier 1 jobs, stripped isolation flags, and uv_build drift."""
    root = _make_workspace(tmp_path, kind="github", approvals=1)
    # 1. Deleting govern from govern.yml fails.
    gov_path = root / ".github" / "workflows" / "govern.yml"
    original_gov = gov_path.read_text("utf-8")
    gov_path.write_text(
        original_gov.split("\n  govern:\n", 1)[0] + "\n", encoding="utf-8"
    )
    msgs = [f.found for f in offline_security_findings(root) if f.found]
    assert any("expected Tier 1 job 'govern' is missing" in m for m in msgs)

    # 2. Restoring govern.yml but removing --no-config (with uv.lock present) fails.
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    gov_path.write_text(original_gov.replace("--no-config", ""), encoding="utf-8")
    msgs_flags = [f.found for f in offline_security_findings(root) if f.found]
    assert any("govern job" in m and "not isolated" in m for m in msgs_flags)
    (root / "uv.lock").unlink()
    gov_path.write_text(original_gov, encoding="utf-8")

    # 3. uv_build cap excluding pinned uv in toolroom.lock fails; aligned cap passes.
    (root / "toolroom.lock").write_text(
        'version = 1\n\n[tools.uv]\nversion = "0.13.12"\n',
        encoding="utf-8",
    )
    pkg_pyproject = root / "packages" / "core" / "pyproject.toml"
    pkg_pyproject.write_text(
        '[build-system]\nrequires = ["uv_build>=0.11,<0.13"]\n'
        'build-backend = "uv_build"\n\n'
        '[project]\nname = "demo-core"\n',
        encoding="utf-8",
    )
    msgs_drift = [f.found for f in offline_security_findings(root) if f.found]
    assert any(
        "packages/core/pyproject.toml" in m and "excludes pinned uv 0.13.12" in m
        for m in msgs_drift
    )

    pkg_pyproject.write_text(
        '[build-system]\nrequires = ["uv_build>=0.11,<0.14"]\n'
        'build-backend = "uv_build"\n\n'
        '[project]\nname = "demo-core"\n',
        encoding="utf-8",
    )
    assert [f for f in offline_security_findings(root) if f.found] == []


def test_live_security_fails_loud_on_403_and_write_default_workflow_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """403 on live reads and write default GITHUB_TOKEN permissions fail loud."""
    from livery.forge import ForgeError

    root = _make_workspace(tmp_path, kind="github", approvals=1)
    fake, repo = _fake_github_repo(
        env_secrets={
            "govern": {"FORGE_ADMIN_TOKEN": "admin"},
            "automation": {"FORGE_TOKEN": "automation"},
            "publish": {"PYPI_TOKEN": "pypi"},
        }
    )

    # Default GITHUB_TOKEN workflow permission == 'write' fails.
    fake._require_repo("acme", "demo").workflow_permissions = "write"
    msgs_wf = [f.found for f in live_security_findings(root, fake, repo) if f.found]
    assert any("default GITHUB_TOKEN permission is 'write'" in m for m in msgs_wf)
    fake._require_repo("acme", "demo").workflow_permissions = "read"

    # 403 on secret_names() (repo and env) fails loud rather than (secrets: none).
    def _deny_secrets(*, environment: str = "") -> tuple[object, ...]:
        raise ForgeError(f"forbidden ({environment or 'repo'})", status=403)

    monkeypatch.setattr(repo, "secret_names", _deny_secrets)
    msgs_sec = [f.found for f in live_security_findings(root, fake, repo) if f.found]
    assert any("cannot read repository-scoped secrets" in m for m in msgs_sec)
    assert any("cannot read secrets for environment 'govern'" in m for m in msgs_sec)

    # 403 on environments() fails loud.
    def _deny_envs() -> tuple[object, ...]:
        raise ForgeError("forbidden envs", status=403)

    monkeypatch.setattr(repo, "environments", _deny_envs)
    msgs_env = [f.found for f in live_security_findings(root, fake, repo) if f.found]
    assert any("cannot read GitHub environments" in m for m in msgs_env)

    # 403 on live protection() inside security_findings fails loud (never green WARN).
    def _deny_prot(_branch: str) -> object:
        raise ForgeError("forbidden protection", status=403)

    monkeypatch.setattr(repo, "protection", _deny_prot)
    top_msgs = [
        f.found for f in security_findings(root, forge=fake, repo=repo) if f.found
    ]
    assert any("live forge security check refused" in m for m in top_msgs)

    # GitLab 403 on secret_names() fails loud.
    gl_root = _make_workspace(tmp_path / "gl", kind="gitlab", approvals=1)
    gl_fake = FakeForge()
    gl_fake.create_repo("acme", "demo", private=True, description="t")
    gl_repo = gl_fake.repository("acme", "demo")
    monkeypatch.setattr(gl_repo, "secret_names", _deny_secrets)
    gl_msgs = [
        f.found for f in live_security_findings(gl_root, gl_fake, gl_repo) if f.found
    ]
    assert any("cannot read GitLab CI variables" in m for m in gl_msgs)


def test_offline_security_check_step_is_registered_in_fm_check_gate(
    tmp_path: Path,
) -> None:
    """Offline security.check runs in fm check, allowing solo mode and failing bugs."""
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import step_for

    step = step_for("security.check")
    assert step is not None
    assert step.phase == "security"

    # Solo workspace (approvals = 0) passes the gate cleanly.
    solo_root = _make_workspace(tmp_path / "solo", kind="github", approvals=0)
    step.run(PhaseContext(root=solo_root))

    # Workspace without [owners] passes the structural gate cleanly.
    no_owners_root = _make_workspace(
        tmp_path / "no-owners", kind="github", owners=False
    )
    step.run(PhaseContext(root=no_owners_root))

    # Structural workflow violation fails the gate step.
    ci_path = solo_root / ".github" / "workflows" / "ci.yml"
    ci_path.write_text(
        ci_path.read_text("utf-8")
        + "\n  oops:\n    runs-on: ubuntu-latest\n    steps:\n"
        + "      - run: echo ${{ secrets.LEAKED }}\n",
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="PR-reachable job 'oops'"):
        step.run(PhaseContext(root=solo_root))


def test_security_version_specifiers_and_workflow_edge_cases(tmp_path: Path) -> None:
    """Exercise PEP 440 uv_build specifier operators and missing-workflow branches."""
    from livery.workshop._security import (
        _version_satisfies_specifiers,
        gate_security_findings,
    )

    assert gate_security_findings(tmp_path / "no-contract") == []

    v = (0, 13, 12)
    assert _version_satisfies_specifiers(v, "") is True
    assert _version_satisfies_specifiers(v, "==0.13.*") is True
    assert _version_satisfies_specifiers(v, "==0.14.*") is False
    assert _version_satisfies_specifiers(v, "!=0.14.*") is True
    assert _version_satisfies_specifiers(v, "!=0.13.*") is False
    assert _version_satisfies_specifiers(v, "==0.13.12") is True
    assert _version_satisfies_specifiers(v, "==0.13.11") is False
    assert _version_satisfies_specifiers(v, "!=0.13.12") is False
    assert _version_satisfies_specifiers(v, "<=0.13.12") is True
    assert _version_satisfies_specifiers(v, "<=0.13.11") is False
    assert _version_satisfies_specifiers(v, ">0.13.0") is True
    assert _version_satisfies_specifiers(v, ">0.13.12") is False
    assert _version_satisfies_specifiers(v, ">=0.14.0") is False
    assert _version_satisfies_specifiers(v, "~=0.13.0") is True
    assert _version_satisfies_specifiers(v, "~=0.14.0") is False
    assert _version_satisfies_specifiers(v, "~=0.12.0") is False

    # GitHub: deleted release.yml fails; secret on unprivileged release build fails.
    gh_root = _make_workspace(tmp_path / "gh", kind="github", approvals=1)
    rel_path = gh_root / ".github" / "workflows" / "release.yml"
    original_rel = rel_path.read_text("utf-8")
    rel_path.write_text(
        original_rel.replace(
            "  build:\n",
            "  build:\n    env:\n      LEAK: ${{ secrets.PYPI_TOKEN }}\n",
            1,
        ),
        encoding="utf-8",
    )
    build_msgs = [f.found for f in offline_security_findings(gh_root) if f.found]
    assert any("unprivileged build job" in m and "PYPI_TOKEN" in m for m in build_msgs)

    rel_path.unlink()
    missing_wf = [f.found for f in offline_security_findings(gh_root) if f.found]
    assert any(
        "expected Tier 1 workflow" in m and "release.yml" in m for m in missing_wf
    )

    # GitLab: deleted Tier 1 govern job fails.
    gl_root = _make_workspace(tmp_path / "gl", kind="gitlab", approvals=1)
    gl_ci = gl_root / ".gitlab-ci.yml"
    gl_ci.write_text(
        gl_ci.read_text("utf-8").split("\ngovern:\n", 1)[0] + "\n", encoding="utf-8"
    )
    gl_msgs = [f.found for f in offline_security_findings(gl_root) if f.found]
    assert any("expected Tier 1 job 'govern' is missing" in m for m in gl_msgs)

    # GitLab: quoted colliding job keys ("release.yml:publish":) stay isolated and
    # terminate preceding job blocks cleanly without tripping queue isolation.
    gl_quoted = _make_workspace(tmp_path / "gl-quoted", kind="gitlab", approvals=1)
    gl_q_ci = gl_quoted / ".gitlab-ci.yml"
    q_text = gl_q_ci.read_text("utf-8")
    q_text = q_text.replace("\npublish:\n", '\n"release.yml:publish":\n', 1)
    q_text += (
        "\nqueue:\n"
        "  stage: release\n"
        "  script:\n"
        "    - python -I -m livery.extensions.queue._entry\n"
        '\n"deploy-examples-status.yml:build":\n'
        "  stage: build\n"
        "  script:\n"
        "    - . ./setup.sh gitlab\n"
    )
    gl_q_ci.write_text(q_text, encoding="utf-8")
    from livery.workshop._security import _gitlab_job_block

    assert "livery.extensions.queue._entry" in _gitlab_job_block(
        q_text, "queue", workflow="queue.yml"
    )
    assert "setup.sh" not in _gitlab_job_block(q_text, "queue", workflow="queue.yml")
    assert "livery.workshop._publish_entry" in _gitlab_job_block(
        q_text, "publish", workflow="release.yml"
    )
    assert _gitlab_job_block(q_text, "missing", workflow="release.yml") == ""
    gl_q_msgs = [f.found for f in offline_security_findings(gl_quoted) if f.found]
    assert not any("expected Tier 1 job 'publish' is missing" in m for m in gl_q_msgs)
    assert not any(
        "queue job in .gitlab-ci.yml is not isolated" in m for m in gl_q_msgs
    )
