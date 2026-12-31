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
    from livery.forge._http import KeepAliveOpener as KeepAliveOpener
    from livery.forge._http import RequestObserver as RequestObserver
    from livery.forge._http import default_opener as default_opener
    from livery.forge._http import dry_run_guard as dry_run_guard
    from livery.forge._http import get_request_observer as get_request_observer
    from livery.forge._http import is_dry_run as is_dry_run
    from livery.forge._http import observe_requests as observe_requests
    from livery.forge._http import set_request_observer as set_request_observer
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

__version__: str

__all__ = [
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

# The module each lazily served name lives in.
_EXPORTS: dict[str, str] = {
    "Admin": "livery.forge._protocol",
    "Annotation": "livery.forge._types",
    "AnnotationLevel": "livery.forge._types",
    "AppToken": "livery.forge._github_app",
    "Asset": "livery.forge._types",
    "Capability": "livery.forge._types",
    "CheckState": "livery.forge._types",
    "Checks": "livery.forge._protocol",
    "Codeowners": "livery.forge._types",
    "CodeownersEntry": "livery.forge._types",
    "CombinedStatus": "livery.forge._types",
    "Comment": "livery.forge._types",
    "Conclusion": "livery.forge._types",
    "CreatedGitHubApp": "livery.forge._github_app",
    "EnvironmentConfig": "livery.forge._types",
    "EnvironmentInfo": "livery.forge._types",
    "Forge": "livery.forge._protocol",
    "ForgeError": "livery.forge._errors",
    "GiteaForge": "livery.forge._gitea",
    "GithubAppAuth": "livery.forge._github_app",
    "GithubForge": "livery.forge._github",
    "GitlabForge": "livery.forge._gitlab",
    "IdentityRole": "livery.forge._github_app",
    "Issue": "livery.forge._types",
    "Issues": "livery.forge._protocol",
    "Job": "livery.forge._types",
    "KeepAliveOpener": "livery.forge._http",
    "Label": "livery.forge._types",
    "MANIFEST_PERMISSIONS": "livery.forge._github_app",
    "MergeCategory": "livery.forge._merge_state",
    "MergeState": "livery.forge._merge_state",
    "PackageVersion": "livery.forge._types",
    "Protection": "livery.forge._types",
    "PullRequest": "livery.forge._types",
    "PullRequests": "livery.forge._protocol",
    "ROLE_PERMISSIONS": "livery.forge._github_app",
    "RateBudget": "livery.forge._types",
    "RateLimited": "livery.forge._errors",
    "Registry": "livery.forge._protocol",
    "RegistryKind": "livery.forge._types",
    "Release": "livery.forge._types",
    "Releases": "livery.forge._protocol",
    "RepoConfig": "livery.forge._types",
    "RepoInfo": "livery.forge._types",
    "Repository": "livery.forge._protocol",
    "RequestObserver": "livery.forge._http",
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
    "Unsupported": "livery.forge._errors",
    "Variables": "livery.forge._protocol",
    "build_app_manifest": "livery.forge._github_app",
    "classify_gitea_merge_refusal": "livery.forge._merge_state",
    "classify_github_mergeable_state": "livery.forge._merge_state",
    "classify_gitlab_detailed_status": "livery.forge._merge_state",
    "classify_merge_refusal": "livery.forge._merge_state",
    "default_opener": "livery.forge._http",
    "dry_run_guard": "livery.forge._http",
    "exchange_manifest_code": "livery.forge._github_app",
    "get_request_observer": "livery.forge._http",
    "gitea_configured_host": "livery.forge._gitea",
    "gitea_is_configured_host": "livery.forge._gitea",
    "gitlab_configured_host": "livery.forge._gitlab",
    "gitlab_is_configured_host": "livery.forge._gitlab",
    "is_dry_run": "livery.forge._http",
    "manifest_form_url": "livery.forge._github_app",
    "merge_state": "livery.forge._merge_state",
    "observe_requests": "livery.forge._http",
    "parse_rsa_private_key_pem": "livery.forge._github_app",
    "render_manifest_redirect_html": "livery.forge._github_app",
    "set_request_observer": "livery.forge._http",
    "sign_app_jwt": "livery.forge._github_app",
}


#: The public packages beneath the root, served whole on first use.
_PACKAGES = ("testing",)


def __getattr__(name: str) -> object:
    """Serve a public name from its module on first use, then keep it."""
    import importlib

    if name == "__version__":
        import importlib.metadata

        value: object = importlib.metadata.version("livery-forge")
    elif name in _PACKAGES:
        value = importlib.import_module(f"livery.forge.{name}")
    else:
        module = _EXPORTS.get(name)
        if module is None:
            raise AttributeError(f"module 'livery.forge' has no attribute {name!r}")
        value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
