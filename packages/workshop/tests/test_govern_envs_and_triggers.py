"""Tests for governed extension environments, stale cleanup, and dynamic triggers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from livery.ci import (
    DispatchTrigger,
    Eq,
    EventRef,
    FormatExpr,
    GithubActions,
    GitlabCI,
    InputRef,
    JobSpec,
    PipelineSpec,
    PushTrigger,
    StepSpec,
    TriggerSpec,
    WorkflowSpec,
)
from livery.footman import Failed, suggest
from livery.forge import (
    EnvironmentConfig,
    RepoConfig,
)
from livery.forge.testing import FakeForge
from livery.workshop import (
    _ci_generate,
    _ci_tasks,
    _declaration,
    _governance,
    _security,
    _triggers,
)
from livery.workshop._governance import (
    DeclaredEnvironment,
    GovernanceContribution,
    merge_governance_contributions,
    parse_governance,
    read_governance_manifest,
    render_governance_manifest,
)


def test_parse_merge_and_render_governance_environments(tmp_path: Path) -> None:
    """``[[governance.environments]]`` parses, merges, refuses conflicts, roundtrips."""
    contrib = parse_governance(
        {
            "environments": [
                {
                    "name": "cloudflare",
                    "name-from": "cloudflare.environment",
                },
                {
                    "name": "github-pages",
                    "name-from": "pages.environment",
                    "protected-branches-only": False,
                    "managed": False,
                },
            ]
        },
        where="test:governance",
    )
    assert contrib.environments == (
        DeclaredEnvironment(
            name="cloudflare",
            protected_branches_only=True,
            managed=True,
            name_from="cloudflare.environment",
        ),
        DeclaredEnvironment(
            name="github-pages",
            protected_branches_only=False,
            managed=False,
            name_from="pages.environment",
        ),
    )
    assert not contrib.is_empty

    # Identical declarations merge idempotently; conflicting declarations refuse.
    merged = merge_governance_contributions([contrib, contrib])
    assert merged == contrib
    conflict = GovernanceContribution(
        environments=(
            DeclaredEnvironment(
                name="cloudflare",
                protected_branches_only=False,
                name_from="cloudflare.environment",
            ),
        )
    )
    with pytest.raises(ValueError, match="conflicting governance environment"):
        merge_governance_contributions([contrib, conflict])

    # Render + read round-trip through .workshop-governance.toml.
    rendered = render_governance_manifest(contrib)
    assert rendered is not None
    assert "[[governance.environments]]" in rendered
    assert 'name-from = "cloudflare.environment"' in rendered
    assert "managed = false" in rendered
    assert "protected-branches-only = false" in rendered
    (tmp_path / _governance.GOVERNANCE_MANIFEST).write_text(rendered, encoding="utf-8")
    assert read_governance_manifest(tmp_path) == contrib

    # Validation refusals for malformed environment declarations.
    with pytest.raises(ValueError, match="environments must be a list"):
        parse_governance({"environments": "cloudflare"})
    with pytest.raises(ValueError, match="must be a table"):
        parse_governance({"environments": ["cloudflare"]})
    with pytest.raises(ValueError, match="non-empty string 'name'"):
        parse_governance({"environments": [{"name": "  "}]})
    with pytest.raises(ValueError, match="'name-from' must be a string"):
        parse_governance({"environments": [{"name": "cf", "name-from": 1}]})
    with pytest.raises(ValueError, match="'protected-branches-only' must be a bool"):
        parse_governance(
            {"environments": [{"name": "cf", "protected-branches-only": "yes"}]}
        )
    with pytest.raises(ValueError, match="'managed' must be a bool"):
        parse_governance({"environments": [{"name": "cf", "managed": "no"}]})


def test_assert_configuration_provisions_declared_and_prunes_stale_environments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Governance creates declared envs, preserves unmanaged ones, and prunes stale."""
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\nrepo = "demo"\n'
        '[ci.environments]\ntools-publish = "tools-publish"\n'
        '[cloudflare]\nenvironment = "cf-prod"\n',
        encoding="utf-8",
    )
    (root / _governance.GOVERNANCE_MANIFEST).write_text(
        "[governance]\n\n"
        "[[governance.environments]]\n"
        'name = "cloudflare"\n'
        'name-from = "cloudflare.environment"\n\n'
        "[[governance.environments]]\n"
        'name = "github-pages"\n'
        "managed = false\n",
        encoding="utf-8",
    )

    forge = FakeForge()
    repo = forge.create_repo("acme", "demo")
    # Seed a stale legacy environment ("bot") and an unmanaged Pages environment.
    repo.configure(
        RepoConfig(
            environments=(
                EnvironmentConfig(name="bot", protected_branches_only=True),
                EnvironmentConfig(name="github-pages", protected_branches_only=False),
            )
        )
    )

    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _root: (repo, "FORGE_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_forge",
        lambda _root: (forge, "FORGE_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(
        _governance,
        "load_contract",
        lambda path: {
            "workspace": {"name": "demo", "extensions": []},
            "forge": {"kind": "github", "owner": "acme", "repo": "demo"},
            "ci": {"environments": {"tools-publish": "tools-publish"}},
        },
    )
    monkeypatch.setattr(_governance, "unknown_owners", lambda *_a, **_kw: ())
    monkeypatch.setattr(_governance, "governance_entries", lambda _root: ())
    monkeypatch.setattr(_triggers, "emitted_triggers", lambda _root: ())

    # Security findings before configure: flags missing declared envs + stale "bot",
    # does NOT flag unmanaged "github-pages".
    monkeypatch.setattr(
        _security,
        "load_contract",
        lambda _path: {
            "forge": {"kind": "github", "owner": "acme", "repo": "demo"},
            "ci": {"environments": {"tools-publish": "tools-publish"}},
        },
    )
    before = _security.live_security_findings(root, forge, repo)
    before_text = "\n".join(f.found for f in before if f.found)
    assert "'tools-publish' is missing" in before_text
    assert "'cf-prod' is missing" in before_text
    assert "'bot' is not declared" in before_text
    assert "github-pages" not in before_text

    # Reconcile via assert_configuration: creates declared, preserves github-pages,
    # deletes stale "bot".
    _governance.assert_configuration(root)
    out = capsys.readouterr().out
    assert "environment 'bot': deleted, no longer declared" in out

    env_map = {env.name: env for env in repo.environments()}
    assert set(env_map) == {
        "govern",
        "automation",
        "publish",
        "tools-publish",
        "cf-prod",
        "github-pages",
    }
    for managed in ("govern", "automation", "publish", "tools-publish", "cf-prod"):
        assert env_map[managed].protected_branches_only is True
    # Unmanaged github-pages kept its original policy untouched.
    assert env_map["github-pages"].protected_branches_only is False

    # After configure, no environment problems remain.
    after = _security.live_security_findings(root, forge, repo)
    env_problems = [
        f.found for f in after if f.found and "environment" in f.found.lower()
    ]
    assert env_problems == []


def test_push_paths_retention_days_and_dynamic_trigger_autocomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``push-paths``, ``retention-days``, and dynamic ``--trigger`` completion work."""
    root = tmp_path / "ws"
    pkg = root / "packages" / "reg"
    pkg.mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n',
        encoding="utf-8",
    )
    (pkg / "workshop.toml").write_text(
        'name = "demo-reg"\n\n'
        "[[ci.trigger]]\n"
        'name = "tool-hosts"\n'
        'task = "extensions"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(_triggers, "_mounted", lambda name: name == "extensions")
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: root)
    assert "tool-hosts" in _ci_tasks._dispatchable_triggers()
    assert "tool-hosts" in _ci_tasks._all_triggers()

    # Verify suggest(...) completion metadata is attached to trigger options.
    from typing import get_args, get_type_hints

    for fn in (
        _ci_tasks.ci_dispatch,
        _ci_tasks.ci_status,
        _ci_tasks.ci_logs,
    ):
        target = getattr(fn, "__wrapped__", fn)
        hint = get_type_hints(target, include_extras=True)["trigger"]
        assert any(isinstance(meta, suggest) for meta in get_args(hint)[1:])

    # Extension [ci.triggers.<name>] with push-paths + [ci.jobs.*.*] retention-days.
    reader = _declaration._Reader("demo", "demo.pkg", tmp_path / "extension.toml")
    ext_triggers = reader.ci_triggers(
        {
            "ci": {
                "triggers": {
                    "tools-publish": {
                        "events": ["push", "workflow_dispatch"],
                        "push-paths": ["packages/reg/**", ".github/workflows/**"],
                    }
                }
            }
        },
        (),
    )
    assert len(ext_triggers) == 1
    assert ext_triggers[0].trigger.push_paths == (
        "packages/reg/**",
        ".github/workflows/**",
    )

    (by_hand,) = reader.ci_triggers(
        {
            "ci": {
                "triggers": {
                    "measure": {
                        "events": ["workflow_dispatch"],
                        "inputs": {
                            "package": {
                                "description": "what to measure",
                                "required": True,
                            },
                            "runner": {"default": "ubuntu-latest"},
                        },
                    }
                }
            }
        },
        (),
    )
    assert by_hand.trigger.inputs == (
        _triggers.Input("package", "what to measure", required=True),
        _triggers.Input("runner", "", default="ubuntu-latest"),
    )
    for table, why in (
        ({"events": ["push"], "inputs": {"a": {}}}, "requires 'workflow_dispatch'"),
        ({"events": ["workflow_dispatch"], "inputs": {"a-b": {}}}, "valid input name"),
        ({"events": ["workflow_dispatch"], "inputs": {"os": {}}}, "valid input name"),
    ):
        with pytest.raises(_declaration.DeclarationError, match=why):
            reader.ci_triggers({"ci": {"triggers": {"bad": table}}}, ())
    with pytest.raises(_declaration.DeclarationError, match="positive number"):
        reader.job(
            "measure",
            "measure",
            {"timeout-minutes": 0},
            ("ci", "jobs"),
            extra_triggers={"measure": by_hand.trigger},
        )

    with pytest.raises(_declaration.DeclarationError, match="requires 'push'"):
        reader.ci_triggers(
            {
                "ci": {
                    "triggers": {
                        "bad": {
                            "events": ["workflow_dispatch"],
                            "push-paths": ["packages/reg/**"],
                        }
                    }
                }
            },
            (),
        )

    ext_job = reader.job(
        "tools-publish",
        "build",
        {
            "publishes": "tools-index",
            "paths": ["dist/tools-index"],
            "retention-days": 1,
        },
        ("ci", "jobs"),
        extra_triggers={"tools-publish": ext_triggers[0].trigger},
    )
    assert ext_job.job.retention_days == 1

    # Verify both GitHub Actions and GitLab CI render push_paths via livery.ci.
    pipeline = PipelineSpec(
        workflows=(
            WorkflowSpec(
                name="tools-publish",
                triggers=TriggerSpec(
                    push=PushTrigger(
                        branches=("main",),
                        paths=("packages/reg/**",),
                    ),
                    workflow_dispatch=DispatchTrigger(),
                ),
                jobs=(
                    JobSpec(
                        name="build",
                        steps=(StepSpec(name="build", run="echo build"),),
                    ),
                ),
            ),
        ),
    )
    gh_yaml = GithubActions().render(pipeline)[".github/workflows/tools-publish.yml"]
    assert "  push:\n" in gh_yaml
    assert "packages/reg/**" in gh_yaml

    gl_yaml = GitlabCI().render(pipeline)[".gitlab-ci.yml"]
    assert "changes:" in gl_yaml
    assert "packages/reg/**" in gl_yaml


def test_govern_entry_bypasses_if_changed_on_manual_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Manual dispatch (workflow_dispatch / GitLab web,api,trigger) reconciles."""
    from livery.workshop import _govern_entry

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )

    applied: list[Path] = []
    monkeypatch.setattr(
        _govern_entry, "assert_configuration", lambda p: applied.append(p)
    )
    monkeypatch.setattr(_govern_entry, "contract_changed", lambda _p: ())
    monkeypatch.setattr(_govern_entry, "_is_initial_branch_push", lambda: False)

    # Normal push with no governed diff -> skipped under --if-changed.
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.delenv("CI_PIPELINE_SOURCE", raising=False)
    _govern_entry.run_govern(root, if_changed=True, in_ci=False)
    assert applied == []
    assert "nothing to reconcile" in capsys.readouterr().out

    # GitHub/Gitea manual workflow_dispatch -> bypasses --if-changed.
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    _govern_entry.run_govern(root, if_changed=True, in_ci=False)
    assert applied == [root]
    assert "manual dispatch" in capsys.readouterr().out

    # GitLab manual pipeline sources (web, api, trigger) -> bypass --if-changed.
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    for source in ("web", "api", "trigger"):
        applied.clear()
        monkeypatch.setenv("CI_PIPELINE_SOURCE", source)
        _govern_entry.run_govern(root, if_changed=True, in_ci=False)
        assert applied == [root]
        assert "manual dispatch" in capsys.readouterr().out


def test_a_job_runs_on_the_runner_that_an_input_names_and_has_its_own_time_limit() -> (
    None
):
    facts: dict[str, Any] = {"timeout_minutes": 30}

    def rendered(*inputs: _triggers.Input, job: _triggers.Job) -> Any:
        trigger = _triggers.Trigger(
            "measure",
            "measure.yml",
            ("workflow_dispatch",),
            jobs=(job,),
            inputs=inputs,
        )
        workflow = _ci_generate._compile_generic_workflow(
            facts, "fm", trigger, (trigger,), host_kind="github-actions"
        )
        assert workflow is not None
        return workflow.jobs[0]

    runner = _triggers.Input("runner", "where", default="ubuntu-latest")
    plain = rendered(runner, job=_triggers.Job("measure"))
    assert (plain.runs_on, plain.timeout_minutes) == ("ubuntu-latest", 30)
    chosen = rendered(
        runner,
        job=_triggers.Job("measure", runner_input="runner", timeout_minutes=90),
    )
    assert (chosen.runs_on, chosen.timeout_minutes) == (InputRef("runner"), 90)
    assert chosen.display_name == FormatExpr(("measure (", InputRef("runner"), ")"))
    (call,) = [step for step in chosen.steps if getattr(step, "name", "") == "Measure"]
    assert call.run.endswith(' --job=measure --os="$WORKSHOP_LEG_OS"')
    assert ("WORKSHOP_LEG_OS", InputRef("runner")) in call.env
    for inputs in ((), (_triggers.Input("runner", "where"),)):
        with pytest.raises(Failed, match="runs on its input 'runner'"):
            rendered(*inputs, job=_triggers.Job("measure", runner_input="runner"))


@pytest.mark.parametrize(
    ("host", "ref"),
    [("github-actions", "refs/heads/trunk"), ("gitlab-ci", "trunk")],
)
def test_a_job_can_run_on_the_default_branch_alone(
    host: _triggers.CIHostKind, ref: str
) -> None:
    job = _triggers.Job("save", if_condition="default-branch")
    trigger = _triggers.Trigger("save", "save.yml", ("workflow_dispatch",), jobs=(job,))
    workflow = _ci_generate._compile_generic_workflow(
        {"default_branch": "trunk"}, "fm", trigger, (trigger,), host_kind=host
    )
    assert workflow is not None
    assert workflow.jobs[0].condition == Eq(EventRef("ref"), ref)


def test_runs_that_were_asked_for_different_things_do_not_wait_for_each_other() -> None:
    package = _triggers.Input("package", "what to measure")
    by_hand = _triggers.Trigger(
        "measure", "measure.yml", ("workflow_dispatch",), inputs=(package,)
    )
    assert _ci_generate._one_at_a_time(by_hand).group == FormatExpr(
        ("measure", "-", InputRef("package"))
    )
    daily = _triggers.Trigger(
        "measure", "measure.yml", ("schedule", "workflow_dispatch"), inputs=(package,)
    )
    assert _ci_generate._one_at_a_time(daily).group == "measure"
