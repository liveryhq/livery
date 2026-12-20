"""Behavioral unit tests covering edge paths in livery.forge.testing.

Covers: testing/__init__.py, _cassette.py, _fake.py, and _conformance.py guards.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from livery.forge import (
    Annotation,
    Asset,
    CodeownersEntry,
    ForgeError,
    Job,
    Protection,
    RateLimited,
    RepoConfig,
    Unsupported,
)
from livery.forge.testing import (
    REDACTED,
    SCENARIOS,
    FakeDriver,
    FakeForge,
    lodge_credentials,
    shared_env_path,
)
from livery.forge.testing._cassette import _scrub, _scrub_fields

_SCENARIO_BY_NAME = {scenario.name: scenario for scenario in SCENARIOS}


# --- testing/__init__.py ------------------------------------------------------


def test_shared_env_path_uses_xdg_and_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert shared_env_path() == tmp_path / "cfg" / "footman" / ".repo.shared.env"

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert shared_env_path() == Path.home() / ".config" / "footman" / ".repo.shared.env"


def test_lodge_credentials_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    envs = tmp_path / "envs"
    envs.mkdir()

    # Plain file in envs dir (not a directory) + invalid TOML + missing url + no token.
    (envs / "README.txt").write_text("ignore", encoding="utf-8")

    bad_toml = envs / "bad-toml"
    bad_toml.mkdir()
    (bad_toml / "lodge.toml").write_text("not = [valid toml", encoding="utf-8")
    (bad_toml / "env").write_text("FORGE_TOKEN=tok\n", encoding="utf-8")

    empty_url = envs / "empty-url"
    empty_url.mkdir()
    (empty_url / "lodge.toml").write_text(
        'forge = "gitea"\nurl = "   "\n', encoding="utf-8"
    )
    (empty_url / "env").write_text("FORGE_TOKEN=tok\n", encoding="utf-8")

    no_token = envs / "no-token"
    no_token.mkdir()
    (no_token / "lodge.toml").write_text(
        'forge = "gitea"\nurl = "http://localhost:3000"\n', encoding="utf-8"
    )
    (no_token / "env").write_text("# comment\nOTHER=1\n\n", encoding="utf-8")

    monkeypatch.delenv("FORGE_CONFORMANCE_LODGE", raising=False)
    assert lodge_credentials("gitea", envs_dir=envs) == {}

    # OSError while reading env file returns {}.
    unreadable = envs / "unreadable"
    unreadable.mkdir()
    (unreadable / "lodge.toml").write_text(
        'forge = "gitea"\nurl = "http://localhost:3001"\n', encoding="utf-8"
    )
    env_path = unreadable / "env"
    env_path.write_text("FORGE_TOKEN=tok\n", encoding="utf-8")

    orig_read_text = Path.read_text

    def _fail_env_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == env_path:
            raise OSError("permission denied")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _fail_env_read)
    assert lodge_credentials("gitea", name="unreadable", envs_dir=envs) == {}
    monkeypatch.setattr(Path, "read_text", orig_read_text)

    # Valid lodge with comments, unrelated keys, and labels.
    labeled = envs / "labeled"
    labeled.mkdir()
    (labeled / "lodge.toml").write_text(
        'forge = "gitea"\nurl = "http://localhost:3002"\nlabels = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (labeled / "env").write_text(
        "# header\nOTHER=abc\nFORGE_TOKEN=secret-123\n", encoding="utf-8"
    )
    creds = lodge_credentials("gitea", envs_dir=envs)
    assert creds == {
        "GITEA_URL": "http://localhost:3002",
        "GITEA_TOKEN": "secret-123",
        "GITEA_RUNNER_LABEL": "ubuntu-latest",
    }


# --- testing/_cassette.py -----------------------------------------------------


def test_cassette_scrub_ignores_empty_secret_and_scrubs_json_fields() -> None:
    assert _scrub("token=abc", ("", "abc")) == f"token={REDACTED}"
    body = '{"runners_token": "glrt-secret", "name": "ok"}'
    scrubbed = _scrub_fields(body, ("runners_token",))
    assert scrubbed == f'{{"runners_token": "{REDACTED}", "name": "ok"}}'


# --- testing/_fake.py ---------------------------------------------------------


def test_fake_forge_faults_helpers_and_edge_branches() -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo")

    # Faults.rate_limited
    fake.faults.rate_limited = 1
    fake.faults.rate_limit_reset = 1_800_000_000.0
    with pytest.raises(RateLimited) as rate_exc:
        repo.checks.status("0" * 40)
    assert rate_exc.value.reset_at == 1_800_000_000.0

    # add_package deduplication + list_packages/delete_package_version branches
    fake.add_package("acme", "python", "pkg", "1.0.0")
    fake.add_package("acme", "python", "pkg", "1.0.0")
    fake.add_package("acme", "python", "pkg", "1.0.0", repo="demo")
    assert len(fake.admin.list_packages("acme", kind="python")) == 1
    assert len(fake.admin.list_packages("acme", kind="python", repo="demo")) == 1
    assert fake.admin.delete_package_version("acme", "python", "pkg", "1.0.0") is True

    # codeowners empty and section transition back to ""
    assert fake.codeowners(()).content == ""
    co = fake.codeowners(
        (
            CodeownersEntry(path="a/**", owners=("alice",), section="Core"),
            CodeownersEntry(path="b/**", owners=("bob",), section=""),
        )
    )
    assert "# Core" in co.content and "b/** @bob" in co.content

    # ensure_pages, default_workflow_permissions, configure(default_branch=...)
    repo.ensure_pages(build_type="legacy")
    assert repo.default_workflow_permissions() == ""
    repo.configure(RepoConfig(default_branch="trunk"))
    assert repo.branch_exists("trunk")

    # Push two branches so multi-run loops exercise non-matching iterations
    sha1 = fake.push("acme", "demo", "b1", outcome="hang")
    sha2 = fake.push("acme", "demo", "b2", outcome="failure")
    run2 = repo.checks.runs(head_sha=sha2)[0]
    job2 = repo.checks.jobs(run2.id)[0]

    # start_runs skips non-matching sha
    fake.start_runs("acme", "demo", sha1)

    # set_failure_reason and add_annotation (match on 2nd run + 404 on unknown job)
    fake.set_failure_reason("acme", "demo", job2.id, "script_failure")
    fake.add_annotation(
        "acme",
        "demo",
        job2.id,
        Annotation(level="failure", message="bad", path="a.py", start_line=1),
    )
    with pytest.raises(ForgeError, match="no job 999999"):
        fake.set_failure_reason("acme", "demo", 999999, "reason")
    with pytest.raises(ForgeError, match="no job 999999"):
        fake.add_annotation(
            "acme",
            "demo",
            999999,
            Annotation(level="notice", message="x", path="a.py", start_line=1),
        )

    # job_log on 2nd run iterates past 1st run
    fake.settle("acme", "demo", sha2)
    assert "concluded failure" in repo.checks.job_log(job2.id)

    # set_outcome updates unsettled run and skips completed run
    fake.set_outcome("acme", "demo", sha1, "success")
    fake.set_outcome("acme", "demo", sha2, "success")

    # add_workflow_run with status="queued" and status="running" and jobs=()
    q_id = fake.add_workflow_run(
        "acme", "demo", sha1, workflow="extra.yml", status="queued", jobs=()
    )
    r_id = fake.add_workflow_run(
        "acme", "demo", sha1, workflow="extra.yml", status="running", jobs=()
    )
    assert q_id != r_id

    # _derived_status returns none when every explicit job is skipped
    sha_skip = fake.push("acme", "demo", "skip-branch")
    skip_run = repo.checks.runs(head_sha=sha_skip)[0]
    fake.set_run_jobs(
        "acme",
        "demo",
        skip_run.id,
        (Job(id=1001, name="gate", status="completed", conclusion="skipped"),),
    )
    assert repo.checks.status(sha_skip).state == "none"


def test_fake_forge_pr_schedule_issue_release_and_capability_guards() -> None:
    fake = FakeForge()
    repo = fake.create_repo("acme", "pr-edges")
    sha = fake.push("acme", "pr-edges", "feat", outcome="hang")
    pr = repo.pr.open("feat", "main", "feat: one")

    # find_by_head_sha misses existing PR and returns None
    assert repo.pr.find_by_head_sha("0" * 40) is None

    # Open PR on missing base raises 422
    with pytest.raises(ForgeError, match="branch no-base does not exist"):
        repo.pr.open("feat", "no-base", "bad")

    # Arm PR, close it (twice for idempotency), then settle -> drops closed armed PR
    repo.pr.arm(pr.number, title="feat: one")
    repo.pr.close(pr.number)
    repo.pr.close(pr.number)
    fake.settle("acme", "pr-edges", sha)
    assert not repo.pr.is_armed(pr.number)

    # merge_now and arm on closed PR raise 405
    with pytest.raises(ForgeError, match="is not open"):
        repo.pr.merge_now(pr.number, title="x")
    with pytest.raises(ForgeError, match="is not open"):
        repo.pr.arm(pr.number, title="x")

    # Reopen, mark conflicting -> arm raises 409
    repo.pr.reopen(pr.number)
    fake.set_conflict("acme", "pr-edges", pr.number, True)
    with pytest.raises(ForgeError, match="merge conflict"):
        repo.pr.arm(pr.number, title="x")
    fake.set_conflict("acme", "pr-edges", pr.number, False)

    # block_on_outdated + behind base -> arm raises 405
    fake.set_protection("acme", "pr-edges", "main", Protection(block_on_outdated=True))
    fake.push("acme", "pr-edges", "main")
    with pytest.raises(ForgeError, match="head branch is behind"):
        repo.pr.arm(pr.number, title="x")

    # Armed PR parked when required_approvals missing, merges once approved
    fake.set_protection("acme", "pr-edges", "main", Protection(required_approvals=1))
    sha_ok = fake.push("acme", "pr-edges", "approved-branch", outcome="hang")
    pr_app = repo.pr.open("approved-branch", "main", "feat: approve")
    repo.pr.arm(pr_app.number, title="feat: approve")
    fake.review("acme", "pr-edges", pr_app.number, "bot", "commented")
    fake.settle("acme", "pr-edges", sha_ok)
    got_parked = repo.pr.get(pr_app.number)
    assert got_parked is not None and not got_parked.merged

    fake.review("acme", "pr-edges", pr_app.number, "reviewer", "approved")
    fake.settle("acme", "pr-edges", sha_ok)
    got_merged = repo.pr.get(pr_app.number)
    assert got_merged is not None and got_merged.merged

    # Reopening a merged PR raises 422
    with pytest.raises(ForgeError, match="has merged and cannot reopen"):
        repo.pr.reopen(pr_app.number)

    # Schedule ensure on missing ref raises 400
    with pytest.raises(ForgeError, match="ref no-ref does not exist"):
        repo.schedule.ensure("nightly", ref="no-ref", cron="0 0 * * *")

    # Issue create with unknown label raises 422
    with pytest.raises(ForgeError, match="label unknown does not exist"):
        repo.issue.create("bad", labels=("unknown",))

    # Release create/assets/download_asset on missing tag/release raise 404
    with pytest.raises(ForgeError, match=r"tag v9\.9\.9 does not exist"):
        repo.release.create("v9.9.9", name="v9.9.9")
    with pytest.raises(ForgeError, match="has no release"):
        repo.release.assets("v9.9.9")
    with pytest.raises(ForgeError, match="has no release"):
        repo.release.download_asset("v9.9.9", "f.txt")

    # Capability gates: scoped_secrets without ci_secrets, no auto_merge, no admin_users
    limited = FakeForge(capabilities=("scoped_secrets",))
    lrepo = limited.create_repo("acme", "limited")
    limited.push("acme", "limited", "f")
    lpr = lrepo.pr.open("f", "main", "t")
    with pytest.raises(Unsupported, match="ci_secrets"):
        lrepo.configure(RepoConfig(environment_secrets={"env": {"K": "V"}}))
    with pytest.raises(Unsupported, match="auto_merge"):
        lrepo.pr.arm(lpr.number, title="t")
    with pytest.raises(Unsupported, match="admin_users"):
        limited.admin.ensure_org_member("acme", "someone")


# --- testing/_conformance.py --------------------------------------------------


def test_conformance_governance_reads_schedule_events_without_auto_merge() -> None:
    fake = FakeForge(capabilities=("required_contexts", "schedule_events"))
    driver = FakeDriver(fake)
    _SCENARIO_BY_NAME["governance-reads"].run(driver)


def test_conformance_release_assets_without_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = FakeDriver()
    from livery.forge.testing._fake import _FakeReleases

    def _no_digest_asset(
        self: _FakeReleases, tag: str, name: str, data: bytes
    ) -> Asset:
        return Asset(name, self._asset_url(tag, name), len(data), digest="")

    monkeypatch.setattr(_FakeReleases, "_asset", _no_digest_asset)
    _SCENARIO_BY_NAME["release-assets"].run(driver)


def _run_with_noop_override(
    scenario_name: str,
    setup: Callable[[FakeDriver], None],
    *,
    capabilities: tuple[Any, ...] | None = None,
) -> None:
    fake = FakeForge() if capabilities is None else FakeForge(capabilities=capabilities)
    driver = FakeDriver(fake)
    setup(driver)
    with pytest.raises(AssertionError):
        _SCENARIO_BY_NAME[scenario_name.replace("_", "-")].run(driver)


def test_conformance_catches_non_compliant_forges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.forge.testing import _fake as fake_mod

    # repo_lifecycle: duplicate create_repo succeeds instead of raising
    def _setup_dup_repo(driver: FakeDriver) -> None:
        orig = driver.fake.create_repo

        def _permissive(owner: str, name: str, **kw: Any) -> Any:
            if (owner, name) in driver.fake._repos:
                return driver.fake.repository(owner, name)
            return orig(owner, name, **kw)

        monkeypatch.setattr(driver.fake, "create_repo", _permissive)

    _run_with_noop_override("repo_lifecycle", _setup_dup_repo)

    # governance_reads: schedule_events succeeds without capability
    def _setup_sched_events(_d: FakeDriver) -> None:
        monkeypatch.setattr(
            fake_mod._FakePullRequests, "schedule_events", lambda self, _n: ()
        )

    _run_with_noop_override(
        "governance_reads", _setup_sched_events, capabilities=("required_contexts",)
    )
    monkeypatch.undo()

    # configure_secrets_declined
    monkeypatch.setattr(fake_mod._FakeRepository, "configure", lambda self, _c: None)
    _run_with_noop_override(
        "configure_secrets_declined", lambda _d: None, capabilities=()
    )
    _run_with_noop_override(
        "configure_required_contexts_declined", lambda _d: None, capabilities=()
    )
    _run_with_noop_override("approvals_declined", lambda _d: None, capabilities=())
    _run_with_noop_override(
        "dismiss_stale_reviews_declined", lambda _d: None, capabilities=()
    )
    _run_with_noop_override("scoped_secrets_declined", lambda _d: None, capabilities=())
    monkeypatch.undo()

    # pr_open_find_get: duplicate open succeeds
    orig_open = fake_mod._FakePullRequests.open

    def _dup_open(
        self: Any, head: str, base: str, title: str, body: str = "", **kw: Any
    ) -> Any:
        try:
            return orig_open(self, head, base, title, body, **kw)
        except ForgeError:
            found = self.find_by_head(head)
            assert found is not None
            return found

    monkeypatch.setattr(fake_mod._FakePullRequests, "open", _dup_open)
    _run_with_noop_override("pr_open_find_get", lambda _d: None)
    monkeypatch.undo()

    # pr_comment: missing PR comment succeeds
    orig_pr_comment = fake_mod._FakePullRequests.comment

    def _lenient_pr_comment(self: Any, number: int, body: str) -> None:
        if number in self._state().prs:
            orig_pr_comment(self, number, body)

    monkeypatch.setattr(fake_mod._FakePullRequests, "comment", _lenient_pr_comment)
    _run_with_noop_override("pr_comment", lambda _d: None)
    monkeypatch.undo()

    # pr_labels: unknown label succeeds, and missing PR add_labels succeeds
    monkeypatch.setattr(
        fake_mod._FakePullRequests, "add_labels", lambda self, _n, _l: None
    )
    _run_with_noop_override("pr_labels", lambda _d: None)
    monkeypatch.undo()

    orig_add_labels = fake_mod._FakePullRequests.add_labels

    def _lenient_missing_pr_labels(
        self: Any, number: int, names: tuple[str, ...]
    ) -> None:
        if number not in self._state().prs:
            return
        orig_add_labels(self, number, names)

    monkeypatch.setattr(
        fake_mod._FakePullRequests, "add_labels", _lenient_missing_pr_labels
    )
    _run_with_noop_override("pr_labels", lambda _d: None)
    monkeypatch.undo()

    # rerun: live run rerun succeeds
    monkeypatch.setattr(
        fake_mod._FakeChecks, "rerun", lambda self, _r, *, failed_only=True: None
    )
    _run_with_noop_override("rerun", lambda _d: None)
    monkeypatch.undo()

    # cancel_run: cancelling terminal run succeeds
    orig_cancel = fake_mod._FakeChecks.cancel_run

    def _lenient_cancel(self: Any, run: int, *, force: bool = False) -> None:
        try:
            orig_cancel(self, run, force=force)
        except ForgeError:
            return

    monkeypatch.setattr(fake_mod._FakeChecks, "cancel_run", _lenient_cancel)
    _run_with_noop_override("cancel_run", lambda _d: None)
    monkeypatch.undo()

    # cancel_run_force_declined: force=True succeeds without capability
    monkeypatch.setattr(
        fake_mod._FakeChecks, "cancel_run", lambda self, _r, *, force=False: None
    )
    _run_with_noop_override(
        "cancel_run_force_declined", lambda _d: None, capabilities=()
    )
    monkeypatch.undo()

    # job_annotations: unknown job returns () & declined succeeds
    orig_ann = fake_mod._FakeChecks.job_annotations

    def _lenient_ann(self: Any, job: int) -> tuple[Annotation, ...]:
        try:
            return orig_ann(self, job)
        except ForgeError:
            return ()

    monkeypatch.setattr(fake_mod._FakeChecks, "job_annotations", _lenient_ann)
    _run_with_noop_override("job_annotations", lambda _d: None)
    monkeypatch.undo()

    monkeypatch.setattr(fake_mod._FakeChecks, "job_annotations", lambda self, _j: ())
    _run_with_noop_override(
        "job_annotations_declined", lambda _d: None, capabilities=()
    )
    monkeypatch.undo()

    # dispatch: missing ref succeeds
    orig_dispatch = fake_mod._FakeChecks.dispatch

    def _lenient_dispatch(self: Any, workflow: str, **kw: Any) -> int | None:
        try:
            return orig_dispatch(self, workflow, **kw)
        except ForgeError:
            return None

    monkeypatch.setattr(fake_mod._FakeChecks, "dispatch", _lenient_dispatch)
    _run_with_noop_override("dispatch", lambda _d: None)
    monkeypatch.undo()

    # schedules_declined: list succeeds without capability
    monkeypatch.setattr(fake_mod._FakeSchedules, "list", lambda self: ())
    _run_with_noop_override("schedules_declined", lambda _d: None, capabilities=())
    monkeypatch.undo()

    # release_by_tag: duplicate create succeeds
    orig_rel_create = fake_mod._FakeReleases.create

    def _lenient_rel_create(self: Any, tag: str, **kw: Any) -> Any:
        try:
            return orig_rel_create(self, tag, **kw)
        except ForgeError:
            return self.get(tag)

    monkeypatch.setattr(fake_mod._FakeReleases, "create", _lenient_rel_create)
    _run_with_noop_override("release_by_tag", lambda _d: None)
    monkeypatch.undo()

    # release_assets: upload without release, duplicate upload, missing download
    orig_upload = fake_mod._FakeReleases.upload_asset

    monkeypatch.setattr(
        fake_mod._FakeReleases,
        "upload_asset",
        lambda self, tag, name, data, **_kw: Asset(name, "u", len(data)),
    )
    _run_with_noop_override("release_assets", lambda _d: None)
    monkeypatch.undo()

    def _dup_upload(
        self: fake_mod._FakeReleases, tag: str, name: str, data: bytes, **kw: Any
    ) -> Asset:
        if tag in self._state().releases and name in self._state().assets.get(tag, {}):
            return self._asset(tag, name, data)
        return orig_upload(self, tag, name, data, **kw)

    monkeypatch.setattr(fake_mod._FakeReleases, "upload_asset", _dup_upload)
    _run_with_noop_override("release_assets", lambda _d: None)
    monkeypatch.undo()

    monkeypatch.setattr(
        fake_mod._FakeReleases, "download_asset", lambda self, _t, _n: b""
    )
    _run_with_noop_override("release_assets", lambda _d: None)
    monkeypatch.undo()

    # issue_update, issue_assign, issue_close, issue_reopen, issue_comment
    orig_i_update = fake_mod._FakeIssues.update

    def _lenient_i_update(self: Any, number: int, **kw: Any) -> None:
        if number in self._state().issues:
            orig_i_update(self, number, **kw)

    monkeypatch.setattr(fake_mod._FakeIssues, "update", _lenient_i_update)
    _run_with_noop_override("issue_update", lambda _d: None)
    monkeypatch.undo()

    orig_i_assign = fake_mod._FakeIssues.assign

    def _lenient_i_assign(self: Any, number: int, assignee: str) -> None:
        if number in self._state().issues:
            orig_i_assign(self, number, assignee)

    monkeypatch.setattr(fake_mod._FakeIssues, "assign", _lenient_i_assign)
    _run_with_noop_override("issue_assign", lambda _d: None)
    monkeypatch.undo()

    orig_i_close = fake_mod._FakeIssues.close

    def _lenient_i_close(self: Any, number: int) -> None:
        if number in self._state().issues:
            orig_i_close(self, number)

    monkeypatch.setattr(fake_mod._FakeIssues, "close", _lenient_i_close)
    _run_with_noop_override("issue_close", lambda _d: None)
    monkeypatch.undo()

    orig_i_reopen = fake_mod._FakeIssues.reopen

    def _lenient_i_reopen(self: Any, number: int) -> None:
        if number in self._state().issues:
            orig_i_reopen(self, number)

    monkeypatch.setattr(fake_mod._FakeIssues, "reopen", _lenient_i_reopen)
    _run_with_noop_override("issue_reopen", lambda _d: None)
    monkeypatch.undo()

    orig_i_comment = fake_mod._FakeIssues.comment

    def _lenient_i_comment(self: Any, number: int, body: str) -> None:
        if number in self._state().issues:
            orig_i_comment(self, number, body)

    monkeypatch.setattr(fake_mod._FakeIssues, "comment", _lenient_i_comment)
    _run_with_noop_override("issue_comment", lambda _d: None)
    monkeypatch.undo()

    orig_i_comments = fake_mod._FakeIssues.comments

    def _lenient_i_comments(self: Any, number: int) -> Any:
        if number not in self._state().issues:
            return ()
        return orig_i_comments(self, number)

    monkeypatch.setattr(fake_mod._FakeIssues, "comments", _lenient_i_comments)
    _run_with_noop_override("issue_comment", lambda _d: None)
    monkeypatch.undo()

    # admin_*_declined scenarios
    monkeypatch.setattr(fake_mod._FakeAdmin, "ensure_org", lambda self, _n, **_k: None)
    _run_with_noop_override("admin_orgs_declined", lambda _d: None, capabilities=())
    monkeypatch.undo()

    monkeypatch.setattr(
        fake_mod._FakeAdmin, "ensure_user", lambda self, *_a, **_k: None
    )
    _run_with_noop_override("admin_users_declined", lambda _d: None, capabilities=())
    monkeypatch.undo()

    monkeypatch.setattr(
        fake_mod._FakeAdmin, "create_token", lambda self, *_a, **_k: "t"
    )
    _run_with_noop_override("admin_users_declined", lambda _d: None, capabilities=())
    monkeypatch.undo()

    monkeypatch.setattr(
        fake_mod._FakeAdmin, "runner_registration_token", lambda self, **_k: "rt"
    )
    _run_with_noop_override("runner_tokens_declined", lambda _d: None, capabilities=())
    monkeypatch.undo()

    monkeypatch.setattr(
        fake_mod._FakeAdmin, "import_repo", lambda self, *_a, **_k: None
    )
    _run_with_noop_override("repo_import_declined", lambda _d: None, capabilities=())
    monkeypatch.undo()

    monkeypatch.setattr(
        fake_mod._FakeAdmin, "list_packages", lambda self, *_a, **_k: ()
    )
    _run_with_noop_override("package_delete_declined", lambda _d: None, capabilities=())
    monkeypatch.undo()

    monkeypatch.setattr(
        fake_mod._FakeAdmin, "delete_package_version", lambda self, *_a, **_k: False
    )
    _run_with_noop_override("package_delete_declined", lambda _d: None, capabilities=())
    monkeypatch.undo()
