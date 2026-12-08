"""The public surface is what each __init__ declares; everything else is private."""

from __future__ import annotations

from pathlib import Path

import livery.forge
import livery.forge.testing


def test_the_surface_is_declared() -> None:
    assert livery.forge.__all__ == [
        "ACTION_PINS",
        "DEFAULT_CI_HOSTS",
        "GITEA_ACTIONS_PINS",
        "GITHUB_ACTIONS_PINS",
        "ROLE_PERMISSIONS",
        "AccessLevel",
        "Annotation",
        "AnnotationLevel",
        "AppToken",
        "ArtifactCollect",
        "ArtifactPublish",
        "Asset",
        "CICapability",
        "CIHost",
        "CIHostKind",
        "CIJobSpec",
        "CITriggerSpec",
        "CIWorkspaceSpec",
        "Capability",
        "CheckState",
        "Checks",
        "Codeowners",
        "CodeownersEntry",
        "CombinedStatus",
        "Comment",
        "Conclusion",
        "ConcurrencySpec",
        "CredentialSpec",
        "EnvironmentConfig",
        "EnvironmentInfo",
        "Forge",
        "ForgeError",
        "GiteaActionsHost",
        "GiteaForge",
        "GithubActionsHost",
        "GithubAppAuth",
        "GithubForge",
        "GitlabCIHost",
        "GitlabForge",
        "HostStepSpec",
        "IdentityRole",
        "Issue",
        "Issues",
        "Job",
        "Label",
        "MergeCategory",
        "MergeState",
        "OidcAudience",
        "Protection",
        "PullRequest",
        "PullRequests",
        "RateBudget",
        "RateLimited",
        "Registry",
        "RegistryKind",
        "Release",
        "Releases",
        "RepoConfig",
        "RepoInfo",
        "Repository",
        "Review",
        "ReviewState",
        "Run",
        "RunStatus",
        "Schedule",
        "ScheduleEvent",
        "ScheduleEventKind",
        "Schedules",
        "SecretInfo",
        "SimpleRegistry",
        "StateFilter",
        "Step",
        "TriggerEvent",
        "TrustLevel",
        "Unsupported",
        "Variables",
        "WorkflowInputSpec",
        "WorkflowRunFilter",
        "__version__",
        "ci_host",
        "classify_gitea_merge_refusal",
        "classify_github_mergeable_state",
        "classify_gitlab_detailed_status",
        "classify_merge_refusal",
        "default_ci_host",
        "gitea_configured_host",
        "gitea_is_configured_host",
        "gitlab_configured_host",
        "gitlab_is_configured_host",
        "merge_state",
        "parse_rsa_private_key_pem",
        "sign_app_jwt",
        "testing",
    ]


def test_the_testing_surface_is_declared() -> None:
    assert livery.forge.testing.__all__ == [
        "FORMAT",
        "REDACTED",
        "RIG_RECORD",
        "SCENARIOS",
        "VOLATILE",
        "Cassette",
        "CassetteError",
        "Exchange",
        "FakeDriver",
        "FakeForge",
        "Faults",
        "ForgeDriver",
        "Outcome",
        "RecordingOpener",
        "ReplayOpener",
        "Scenario",
        "UrlOpener",
        "rig_record_path",
        "shared_env_path",
    ]


def test_every_other_module_is_underscore_named() -> None:
    package = Path(livery.forge.__file__).parent
    for module in package.rglob("*.py"):
        if module.name != "__init__.py":
            assert module.name.startswith("_"), (
                f"{module.name} is public by name: modules are private, "
                "and public names are re-exported by the package"
            )
