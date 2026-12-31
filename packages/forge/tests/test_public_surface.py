"""The public surface is what each __init__ declares; everything else is private."""

from __future__ import annotations

from pathlib import Path

import livery.forge
import livery.forge.testing


def test_the_surface_is_declared() -> None:
    assert livery.forge.__all__ == [
        "MANIFEST_PERMISSIONS",
        "ROLE_PERMISSIONS",
        "Admin",
        "Annotation",
        "AnnotationLevel",
        "AppToken",
        "Asset",
        "Capability",
        "CheckState",
        "Checks",
        "Codeowners",
        "CodeownersEntry",
        "CombinedStatus",
        "Comment",
        "Conclusion",
        "CreatedGitHubApp",
        "EnvironmentConfig",
        "EnvironmentInfo",
        "Forge",
        "ForgeError",
        "GiteaForge",
        "GithubAppAuth",
        "GithubForge",
        "GitlabForge",
        "IdentityRole",
        "Issue",
        "Issues",
        "Job",
        "KeepAliveOpener",
        "Label",
        "MergeCategory",
        "MergeState",
        "PackageVersion",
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
        "RequestObserver",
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
        "Unsupported",
        "Variables",
        "__version__",
        "build_app_manifest",
        "classify_gitea_merge_refusal",
        "classify_github_mergeable_state",
        "classify_gitlab_detailed_status",
        "classify_merge_refusal",
        "default_opener",
        "dry_run_guard",
        "exchange_manifest_code",
        "get_request_observer",
        "gitea_configured_host",
        "gitea_is_configured_host",
        "gitlab_configured_host",
        "gitlab_is_configured_host",
        "is_dry_run",
        "manifest_form_url",
        "merge_state",
        "observe_requests",
        "parse_rsa_private_key_pem",
        "render_manifest_redirect_html",
        "set_request_observer",
        "sign_app_jwt",
        "testing",
    ]


def test_the_testing_surface_is_declared() -> None:
    assert livery.forge.testing.__all__ == [
        "FORMAT",
        "REDACTED",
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
        "lodge_credentials",
        "lodge_envs_dir",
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
