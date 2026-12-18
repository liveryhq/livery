"""One interface to GitHub, Gitea, and GitLab.

The protocols are the whole surface: livery.forge.Forge for one
server, livery.forge.Repository for one repository on it, and
livery.forge.Registry for one package index. Every verb exists because
a development workflow uses it; a verb no workflow uses is removed.
The protocols are frozen: every backend, the verified fake included,
passes the one conformance suite in livery.forge.testing, and a change
to a verb now is a compatibility event, not a draft edit.

Runtime dependencies are the standard library and nothing else; a
workspace test enforces it.
"""

from __future__ import annotations

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module on first use, so a program
# that mounts the forge's tasks, or reads one type, never pays for the
# three backends it does not touch.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.forge import testing as testing
    from livery.forge._ci_actions import ACTION_PINS as ACTION_PINS
    from livery.forge._ci_actions import GITEA_ACTIONS_PINS as GITEA_ACTIONS_PINS
    from livery.forge._ci_actions import GITHUB_ACTIONS_PINS as GITHUB_ACTIONS_PINS
    from livery.forge._ci_actions import GiteaActionsHost as GiteaActionsHost
    from livery.forge._ci_actions import GithubActionsHost as GithubActionsHost
    from livery.forge._ci_gitlab import GitlabCIHost as GitlabCIHost
    from livery.forge._ci_hosts import DEFAULT_CI_HOSTS as DEFAULT_CI_HOSTS
    from livery.forge._ci_hosts import ci_host as ci_host
    from livery.forge._ci_hosts import default_ci_host as default_ci_host
    from livery.forge._ci_protocol import CIHost as CIHost
    from livery.forge._ci_types import AccessLevel as AccessLevel
    from livery.forge._ci_types import ArtifactCollect as ArtifactCollect
    from livery.forge._ci_types import ArtifactPublish as ArtifactPublish
    from livery.forge._ci_types import CICapability as CICapability
    from livery.forge._ci_types import CIHostKind as CIHostKind
    from livery.forge._ci_types import CIJobSpec as CIJobSpec
    from livery.forge._ci_types import CITriggerSpec as CITriggerSpec
    from livery.forge._ci_types import CIWorkspaceSpec as CIWorkspaceSpec
    from livery.forge._ci_types import ConcurrencySpec as ConcurrencySpec
    from livery.forge._ci_types import CredentialSpec as CredentialSpec
    from livery.forge._ci_types import HostStepSpec as HostStepSpec
    from livery.forge._ci_types import OidcAudience as OidcAudience
    from livery.forge._ci_types import TriggerEvent as TriggerEvent
    from livery.forge._ci_types import TrustLevel as TrustLevel
    from livery.forge._ci_types import WorkflowInputSpec as WorkflowInputSpec
    from livery.forge._ci_types import WorkflowRunFilter as WorkflowRunFilter
    from livery.forge._errors import ForgeError as ForgeError
    from livery.forge._errors import RateLimited as RateLimited
    from livery.forge._errors import Unsupported as Unsupported
    from livery.forge._gitea import GiteaForge as GiteaForge
    from livery.forge._gitea import gitea_configured_host as gitea_configured_host
    from livery.forge._gitea import gitea_is_configured_host as gitea_is_configured_host
    from livery.forge._github import GithubForge as GithubForge
    from livery.forge._github_app import MANIFEST_PERMISSIONS as MANIFEST_PERMISSIONS
    from livery.forge._github_app import ROLE_PERMISSIONS as ROLE_PERMISSIONS
    from livery.forge._github_app import AppToken as AppToken
    from livery.forge._github_app import CreatedGitHubApp as CreatedGitHubApp
    from livery.forge._github_app import GithubAppAuth as GithubAppAuth
    from livery.forge._github_app import IdentityRole as IdentityRole
    from livery.forge._github_app import build_app_manifest as build_app_manifest
    from livery.forge._github_app import (
        exchange_manifest_code as exchange_manifest_code,
    )
    from livery.forge._github_app import manifest_form_url as manifest_form_url
    from livery.forge._github_app import (
        parse_rsa_private_key_pem as parse_rsa_private_key_pem,
    )
    from livery.forge._github_app import (
        render_manifest_redirect_html as render_manifest_redirect_html,
    )
    from livery.forge._github_app import sign_app_jwt as sign_app_jwt
    from livery.forge._gitlab import GitlabForge as GitlabForge
    from livery.forge._gitlab import gitlab_configured_host as gitlab_configured_host
    from livery.forge._gitlab import (
        gitlab_is_configured_host as gitlab_is_configured_host,
    )
    from livery.forge._http import dry_run_guard as dry_run_guard
    from livery.forge._http import is_dry_run as is_dry_run
    from livery.forge._merge_state import MergeCategory as MergeCategory
    from livery.forge._merge_state import MergeState as MergeState
    from livery.forge._merge_state import (
        classify_gitea_merge_refusal as classify_gitea_merge_refusal,
    )
    from livery.forge._merge_state import (
        classify_github_mergeable_state as classify_github_mergeable_state,
    )
    from livery.forge._merge_state import (
        classify_gitlab_detailed_status as classify_gitlab_detailed_status,
    )
    from livery.forge._merge_state import (
        classify_merge_refusal as classify_merge_refusal,
    )
    from livery.forge._merge_state import merge_state as merge_state
    from livery.forge._protocol import Admin as Admin
    from livery.forge._protocol import Checks as Checks
    from livery.forge._protocol import Forge as Forge
    from livery.forge._protocol import Issues as Issues
    from livery.forge._protocol import PullRequests as PullRequests
    from livery.forge._protocol import Registry as Registry
    from livery.forge._protocol import Releases as Releases
    from livery.forge._protocol import Repository as Repository
    from livery.forge._protocol import Schedules as Schedules
    from livery.forge._protocol import Variables as Variables
    from livery.forge._registry import SimpleRegistry as SimpleRegistry
    from livery.forge._types import Annotation as Annotation
    from livery.forge._types import AnnotationLevel as AnnotationLevel
    from livery.forge._types import Asset as Asset
    from livery.forge._types import Capability as Capability
    from livery.forge._types import CheckState as CheckState
    from livery.forge._types import Codeowners as Codeowners
    from livery.forge._types import CodeownersEntry as CodeownersEntry
    from livery.forge._types import CombinedStatus as CombinedStatus
    from livery.forge._types import Comment as Comment
    from livery.forge._types import Conclusion as Conclusion
    from livery.forge._types import EnvironmentConfig as EnvironmentConfig
    from livery.forge._types import EnvironmentInfo as EnvironmentInfo
    from livery.forge._types import Issue as Issue
    from livery.forge._types import Job as Job
    from livery.forge._types import Label as Label
    from livery.forge._types import PackageVersion as PackageVersion
    from livery.forge._types import Protection as Protection
    from livery.forge._types import PullRequest as PullRequest
    from livery.forge._types import RateBudget as RateBudget
    from livery.forge._types import RegistryKind as RegistryKind
    from livery.forge._types import Release as Release
    from livery.forge._types import RepoConfig as RepoConfig
    from livery.forge._types import RepoInfo as RepoInfo
    from livery.forge._types import Review as Review
    from livery.forge._types import ReviewState as ReviewState
    from livery.forge._types import Run as Run
    from livery.forge._types import RunStatus as RunStatus
    from livery.forge._types import Schedule as Schedule
    from livery.forge._types import ScheduleEvent as ScheduleEvent
    from livery.forge._types import ScheduleEventKind as ScheduleEventKind
    from livery.forge._types import SecretInfo as SecretInfo
    from livery.forge._types import StateFilter as StateFilter
    from livery.forge._types import Step as Step

__version__ = "0.15.3"

__all__ = [
    "ACTION_PINS",
    "DEFAULT_CI_HOSTS",
    "GITEA_ACTIONS_PINS",
    "GITHUB_ACTIONS_PINS",
    "MANIFEST_PERMISSIONS",
    "ROLE_PERMISSIONS",
    "AccessLevel",
    "Admin",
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
    "CreatedGitHubApp",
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
    "build_app_manifest",
    "ci_host",
    "classify_gitea_merge_refusal",
    "classify_github_mergeable_state",
    "classify_gitlab_detailed_status",
    "classify_merge_refusal",
    "default_ci_host",
    "dry_run_guard",
    "exchange_manifest_code",
    "gitea_configured_host",
    "gitea_is_configured_host",
    "gitlab_configured_host",
    "gitlab_is_configured_host",
    "is_dry_run",
    "manifest_form_url",
    "merge_state",
    "parse_rsa_private_key_pem",
    "render_manifest_redirect_html",
    "sign_app_jwt",
    "testing",
]

# The module each lazily served name lives in.
_EXPORTS: dict[str, str] = {
    "ACTION_PINS": "livery.forge._ci_actions",
    "AccessLevel": "livery.forge._ci_types",
    "Admin": "livery.forge._protocol",
    "Annotation": "livery.forge._types",
    "AnnotationLevel": "livery.forge._types",
    "AppToken": "livery.forge._github_app",
    "ArtifactCollect": "livery.forge._ci_types",
    "ArtifactPublish": "livery.forge._ci_types",
    "Asset": "livery.forge._types",
    "CICapability": "livery.forge._ci_types",
    "CIHost": "livery.forge._ci_protocol",
    "CIHostKind": "livery.forge._ci_types",
    "CIJobSpec": "livery.forge._ci_types",
    "CITriggerSpec": "livery.forge._ci_types",
    "CIWorkspaceSpec": "livery.forge._ci_types",
    "Capability": "livery.forge._types",
    "CheckState": "livery.forge._types",
    "Checks": "livery.forge._protocol",
    "Codeowners": "livery.forge._types",
    "CodeownersEntry": "livery.forge._types",
    "CombinedStatus": "livery.forge._types",
    "Comment": "livery.forge._types",
    "Conclusion": "livery.forge._types",
    "ConcurrencySpec": "livery.forge._ci_types",
    "CreatedGitHubApp": "livery.forge._github_app",
    "CredentialSpec": "livery.forge._ci_types",
    "DEFAULT_CI_HOSTS": "livery.forge._ci_hosts",
    "EnvironmentConfig": "livery.forge._types",
    "EnvironmentInfo": "livery.forge._types",
    "Forge": "livery.forge._protocol",
    "ForgeError": "livery.forge._errors",
    "GITEA_ACTIONS_PINS": "livery.forge._ci_actions",
    "GITHUB_ACTIONS_PINS": "livery.forge._ci_actions",
    "GiteaActionsHost": "livery.forge._ci_actions",
    "GiteaForge": "livery.forge._gitea",
    "GithubActionsHost": "livery.forge._ci_actions",
    "GithubAppAuth": "livery.forge._github_app",
    "GithubForge": "livery.forge._github",
    "GitlabCIHost": "livery.forge._ci_gitlab",
    "GitlabForge": "livery.forge._gitlab",
    "HostStepSpec": "livery.forge._ci_types",
    "IdentityRole": "livery.forge._github_app",
    "Issue": "livery.forge._types",
    "Issues": "livery.forge._protocol",
    "Job": "livery.forge._types",
    "Label": "livery.forge._types",
    "MANIFEST_PERMISSIONS": "livery.forge._github_app",
    "MergeCategory": "livery.forge._merge_state",
    "MergeState": "livery.forge._merge_state",
    "OidcAudience": "livery.forge._ci_types",
    "PackageVersion": "livery.forge._types",
    "Protection": "livery.forge._types",
    "PullRequest": "livery.forge._types",
    "PullRequests": "livery.forge._protocol",
    "ROLE_PERMISSIONS": "livery.forge._github_app",
    "Registry": "livery.forge._protocol",
    "RegistryKind": "livery.forge._types",
    "Release": "livery.forge._types",
    "Releases": "livery.forge._protocol",
    "RepoConfig": "livery.forge._types",
    "RepoInfo": "livery.forge._types",
    "RateBudget": "livery.forge._types",
    "RateLimited": "livery.forge._errors",
    "Repository": "livery.forge._protocol",
    "Review": "livery.forge._types",
    "ReviewState": "livery.forge._types",
    "Run": "livery.forge._types",
    "RunStatus": "livery.forge._types",
    "Schedule": "livery.forge._types",
    "ScheduleEvent": "livery.forge._types",
    "ScheduleEventKind": "livery.forge._types",
    "Schedules": "livery.forge._protocol",
    "SecretInfo": "livery.forge._types",
    "SimpleRegistry": "livery.forge._registry",
    "StateFilter": "livery.forge._types",
    "Step": "livery.forge._types",
    "TriggerEvent": "livery.forge._ci_types",
    "TrustLevel": "livery.forge._ci_types",
    "Unsupported": "livery.forge._errors",
    "Variables": "livery.forge._protocol",
    "WorkflowInputSpec": "livery.forge._ci_types",
    "WorkflowRunFilter": "livery.forge._ci_types",
    "build_app_manifest": "livery.forge._github_app",
    "ci_host": "livery.forge._ci_hosts",
    "classify_gitea_merge_refusal": "livery.forge._merge_state",
    "classify_github_mergeable_state": "livery.forge._merge_state",
    "classify_gitlab_detailed_status": "livery.forge._merge_state",
    "classify_merge_refusal": "livery.forge._merge_state",
    "default_ci_host": "livery.forge._ci_hosts",
    "dry_run_guard": "livery.forge._http",
    "exchange_manifest_code": "livery.forge._github_app",
    "gitea_configured_host": "livery.forge._gitea",
    "gitea_is_configured_host": "livery.forge._gitea",
    "gitlab_configured_host": "livery.forge._gitlab",
    "gitlab_is_configured_host": "livery.forge._gitlab",
    "is_dry_run": "livery.forge._http",
    "manifest_form_url": "livery.forge._github_app",
    "merge_state": "livery.forge._merge_state",
    "parse_rsa_private_key_pem": "livery.forge._github_app",
    "render_manifest_redirect_html": "livery.forge._github_app",
    "sign_app_jwt": "livery.forge._github_app",
}


#: The public packages beneath the root, served whole on first use.
_PACKAGES = ("testing",)


def __getattr__(name: str) -> object:
    """Serve a public name from its module on first use, then keep it."""
    import importlib

    if name in _PACKAGES:
        value: object = importlib.import_module(f"livery.forge.{name}")
    else:
        module = _EXPORTS.get(name)
        if module is None:
            raise AttributeError(f"module 'livery.forge' has no attribute {name!r}")
        value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
