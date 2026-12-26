"""Host-neutral CI workflow compiler for GitHub Actions, Gitea Actions, and GitLab CI.

Build a [livery.ci.PipelineSpec][] from typed IR specs and structured
expression nodes, select a [livery.ci.Backend][] via [livery.ci.backend][]
or [livery.ci.default_backend][], and render deterministic workflow files.

Runtime dependencies are the Python standard library and nothing else.
"""

from __future__ import annotations

# Literal-False spelling honoured by type checkers without importing `typing`
# at runtime; `__getattr__` loads each symbol lazily from its private module.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.ci import testing as testing
    from livery.ci._actions import ACTION_PINS as ACTION_PINS
    from livery.ci._actions import GITEA_ACTIONS_PINS as GITEA_ACTIONS_PINS
    from livery.ci._actions import GITHUB_ACTIONS_PINS as GITHUB_ACTIONS_PINS
    from livery.ci._actions import GiteaActions as GiteaActions
    from livery.ci._actions import GithubActions as GithubActions
    from livery.ci._errors import CIError as CIError
    from livery.ci._errors import ExpressionError as ExpressionError
    from livery.ci._errors import Unsupported as Unsupported
    from livery.ci._expr import Always as Always
    from livery.ci._expr import And as And
    from livery.ci._expr import Coalesce as Coalesce
    from livery.ci._expr import Condition as Condition
    from livery.ci._expr import Contains as Contains
    from livery.ci._expr import DefaultToken as DefaultToken
    from livery.ci._expr import EnvRef as EnvRef
    from livery.ci._expr import Eq as Eq
    from livery.ci._expr import EventField as EventField
    from livery.ci._expr import EventRef as EventRef
    from livery.ci._expr import Expr as Expr
    from livery.ci._expr import ExprValue as ExprValue
    from livery.ci._expr import FormatExpr as FormatExpr
    from livery.ci._expr import HashFiles as HashFiles
    from livery.ci._expr import IfElse as IfElse
    from livery.ci._expr import In as In
    from livery.ci._expr import InputRef as InputRef
    from livery.ci._expr import LiteralVal as LiteralVal
    from livery.ci._expr import MatrixRef as MatrixRef
    from livery.ci._expr import Ne as Ne
    from livery.ci._expr import NeedResultRef as NeedResultRef
    from livery.ci._expr import Not as Not
    from livery.ci._expr import Or as Or
    from livery.ci._expr import OutputRef as OutputRef
    from livery.ci._expr import RunnerField as RunnerField
    from livery.ci._expr import RunnerRef as RunnerRef
    from livery.ci._expr import SecretRef as SecretRef
    from livery.ci._expr import StepOutputRef as StepOutputRef
    from livery.ci._expr import VarRef as VarRef
    from livery.ci._expr import reject_foreign_syntax as reject_foreign_syntax
    from livery.ci._gitlab import GitlabCI as GitlabCI
    from livery.ci._ir import ALL_CAPABILITIES as ALL_CAPABILITIES
    from livery.ci._ir import AccessLevel as AccessLevel
    from livery.ci._ir import ArtifactDownloadSpec as ArtifactDownloadSpec
    from livery.ci._ir import ArtifactUploadSpec as ArtifactUploadSpec
    from livery.ci._ir import CacheMode as CacheMode
    from livery.ci._ir import CacheSpec as CacheSpec
    from livery.ci._ir import Capability as Capability
    from livery.ci._ir import CheckoutSpec as CheckoutSpec
    from livery.ci._ir import ChildStrategy as ChildStrategy
    from livery.ci._ir import ChildTriggerSpec as ChildTriggerSpec
    from livery.ci._ir import ConcurrencySpec as ConcurrencySpec
    from livery.ci._ir import CredentialSpec as CredentialSpec
    from livery.ci._ir import DispatchTrigger as DispatchTrigger
    from livery.ci._ir import InputType as InputType
    from livery.ci._ir import JobSpec as JobSpec
    from livery.ci._ir import MatrixSpec as MatrixSpec
    from livery.ci._ir import MissingFilesBehavior as MissingFilesBehavior
    from livery.ci._ir import OidcAudience as OidcAudience
    from livery.ci._ir import PagesDeploySpec as PagesDeploySpec
    from livery.ci._ir import PipelineSpec as PipelineSpec
    from livery.ci._ir import PullRequestTrigger as PullRequestTrigger
    from livery.ci._ir import PushTrigger as PushTrigger
    from livery.ci._ir import ScheduleTrigger as ScheduleTrigger
    from livery.ci._ir import SetupUvSpec as SetupUvSpec
    from livery.ci._ir import Step as Step
    from livery.ci._ir import StepSpec as StepSpec
    from livery.ci._ir import TriggerSpec as TriggerSpec
    from livery.ci._ir import TrustLevel as TrustLevel
    from livery.ci._ir import WorkflowInputSpec as WorkflowInputSpec
    from livery.ci._ir import WorkflowRunFilter as WorkflowRunFilter
    from livery.ci._ir import WorkflowSpec as WorkflowSpec
    from livery.ci._ir import ZeroCheckoutRefCheckSpec as ZeroCheckoutRefCheckSpec
    from livery.ci._protocol import Backend as Backend
    from livery.ci._registry import DEFAULT_BACKENDS as DEFAULT_BACKENDS
    from livery.ci._registry import BackendFactory as BackendFactory
    from livery.ci._registry import backend as backend
    from livery.ci._registry import default_backend as default_backend
    from livery.ci._registry import register_backend as register_backend
    from livery.ci._registry import registered_backends as registered_backends
    from livery.ci._registry import unregister_backend as unregister_backend
    from livery.ci._yaml import DEFAULT_PATH_GLOB_LIMIT as DEFAULT_PATH_GLOB_LIMIT
    from livery.ci._yaml import compact_path_globs as compact_path_globs

__version__: str
"""Package version of `livery-ci`."""

__all__ = [
    "ACTION_PINS",
    "ALL_CAPABILITIES",
    "DEFAULT_BACKENDS",
    "DEFAULT_PATH_GLOB_LIMIT",
    "GITEA_ACTIONS_PINS",
    "GITHUB_ACTIONS_PINS",
    "AccessLevel",
    "Always",
    "And",
    "ArtifactDownloadSpec",
    "ArtifactUploadSpec",
    "Backend",
    "BackendFactory",
    "CIError",
    "CacheMode",
    "CacheSpec",
    "Capability",
    "CheckoutSpec",
    "ChildStrategy",
    "ChildTriggerSpec",
    "Coalesce",
    "ConcurrencySpec",
    "Condition",
    "Contains",
    "CredentialSpec",
    "DefaultToken",
    "DispatchTrigger",
    "EnvRef",
    "Eq",
    "EventField",
    "EventRef",
    "Expr",
    "ExprValue",
    "ExpressionError",
    "FormatExpr",
    "GiteaActions",
    "GithubActions",
    "GitlabCI",
    "HashFiles",
    "IfElse",
    "In",
    "InputRef",
    "InputType",
    "JobSpec",
    "LiteralVal",
    "MatrixRef",
    "MatrixSpec",
    "MissingFilesBehavior",
    "Ne",
    "NeedResultRef",
    "Not",
    "OidcAudience",
    "Or",
    "OutputRef",
    "PagesDeploySpec",
    "PipelineSpec",
    "PullRequestTrigger",
    "PushTrigger",
    "RunnerField",
    "RunnerRef",
    "ScheduleTrigger",
    "SecretRef",
    "SetupUvSpec",
    "Step",
    "StepOutputRef",
    "StepSpec",
    "TriggerSpec",
    "TrustLevel",
    "Unsupported",
    "VarRef",
    "WorkflowInputSpec",
    "WorkflowRunFilter",
    "WorkflowSpec",
    "ZeroCheckoutRefCheckSpec",
    "__version__",
    "backend",
    "compact_path_globs",
    "default_backend",
    "register_backend",
    "registered_backends",
    "reject_foreign_syntax",
    "testing",
    "unregister_backend",
]

_EXPORTS: dict[str, str] = {
    "ACTION_PINS": "livery.ci._actions",
    "ALL_CAPABILITIES": "livery.ci._ir",
    "AccessLevel": "livery.ci._ir",
    "Always": "livery.ci._expr",
    "And": "livery.ci._expr",
    "ArtifactDownloadSpec": "livery.ci._ir",
    "ArtifactUploadSpec": "livery.ci._ir",
    "Backend": "livery.ci._protocol",
    "BackendFactory": "livery.ci._registry",
    "CIError": "livery.ci._errors",
    "CacheMode": "livery.ci._ir",
    "CacheSpec": "livery.ci._ir",
    "Capability": "livery.ci._ir",
    "CheckoutSpec": "livery.ci._ir",
    "ChildStrategy": "livery.ci._ir",
    "ChildTriggerSpec": "livery.ci._ir",
    "Coalesce": "livery.ci._expr",
    "ConcurrencySpec": "livery.ci._ir",
    "Condition": "livery.ci._expr",
    "Contains": "livery.ci._expr",
    "CredentialSpec": "livery.ci._ir",
    "DEFAULT_BACKENDS": "livery.ci._registry",
    "DEFAULT_PATH_GLOB_LIMIT": "livery.ci._yaml",
    "DefaultToken": "livery.ci._expr",
    "DispatchTrigger": "livery.ci._ir",
    "EnvRef": "livery.ci._expr",
    "Eq": "livery.ci._expr",
    "EventField": "livery.ci._expr",
    "EventRef": "livery.ci._expr",
    "Expr": "livery.ci._expr",
    "ExprValue": "livery.ci._expr",
    "ExpressionError": "livery.ci._errors",
    "FormatExpr": "livery.ci._expr",
    "GITEA_ACTIONS_PINS": "livery.ci._actions",
    "GITHUB_ACTIONS_PINS": "livery.ci._actions",
    "GiteaActions": "livery.ci._actions",
    "GithubActions": "livery.ci._actions",
    "GitlabCI": "livery.ci._gitlab",
    "HashFiles": "livery.ci._expr",
    "IfElse": "livery.ci._expr",
    "In": "livery.ci._expr",
    "InputRef": "livery.ci._expr",
    "InputType": "livery.ci._ir",
    "JobSpec": "livery.ci._ir",
    "LiteralVal": "livery.ci._expr",
    "MatrixRef": "livery.ci._expr",
    "MatrixSpec": "livery.ci._ir",
    "MissingFilesBehavior": "livery.ci._ir",
    "Ne": "livery.ci._expr",
    "NeedResultRef": "livery.ci._expr",
    "Not": "livery.ci._expr",
    "OidcAudience": "livery.ci._ir",
    "Or": "livery.ci._expr",
    "OutputRef": "livery.ci._expr",
    "PagesDeploySpec": "livery.ci._ir",
    "PipelineSpec": "livery.ci._ir",
    "PullRequestTrigger": "livery.ci._ir",
    "PushTrigger": "livery.ci._ir",
    "RunnerField": "livery.ci._expr",
    "RunnerRef": "livery.ci._expr",
    "ScheduleTrigger": "livery.ci._ir",
    "SecretRef": "livery.ci._expr",
    "SetupUvSpec": "livery.ci._ir",
    "Step": "livery.ci._ir",
    "StepOutputRef": "livery.ci._expr",
    "StepSpec": "livery.ci._ir",
    "TriggerSpec": "livery.ci._ir",
    "TrustLevel": "livery.ci._ir",
    "Unsupported": "livery.ci._errors",
    "VarRef": "livery.ci._expr",
    "WorkflowInputSpec": "livery.ci._ir",
    "WorkflowRunFilter": "livery.ci._ir",
    "WorkflowSpec": "livery.ci._ir",
    "ZeroCheckoutRefCheckSpec": "livery.ci._ir",
    "backend": "livery.ci._registry",
    "compact_path_globs": "livery.ci._yaml",
    "default_backend": "livery.ci._registry",
    "register_backend": "livery.ci._registry",
    "registered_backends": "livery.ci._registry",
    "reject_foreign_syntax": "livery.ci._expr",
    "unregister_backend": "livery.ci._registry",
}

_PACKAGES = ("testing",)


def __getattr__(name: str) -> object:
    """Serve a public name from its private module on first use, then cache it."""
    import importlib

    if name == "__version__":
        import importlib.metadata

        value: object = importlib.metadata.version("livery-ci")
    elif name in _PACKAGES:
        value = importlib.import_module(f"livery.ci.{name}")
    else:
        module = _EXPORTS.get(name)
        if module is None:
            raise AttributeError(f"module 'livery.ci' has no attribute {name!r}")
        value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
